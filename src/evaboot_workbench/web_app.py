"""Local HTTP web workbench (127.0.0.1) for interactive 5-minute demo recording and trace inspection."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .audience_policy import (
    replay_policy,
    compare_policy_replays,
    evaluate_policy_suite,
    load_audience_fixture,
)
from .export_resume import (
    ClientInterruptedAfterAckError,
    ExportReviewManager,
    LocalEvabootProviderSimulator,
    PlanApprovalError,
    load_export_overlap_fixture,
)
from .model_adapter import LocalModelAdapter
from .observability import TraceStore
from .outreach_memory import OutreachMemoryEngine, load_outreach_fixture
from .pipeline import run_complete_traced_demo


_STATIC = Path(__file__).with_name("static")
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/manrope.woff2": ("manrope.woff2", "font/woff2"),
    **{f"/{name}.css": (f"{name}.css", "text/css") for name in ("app", "audience", "memory")},
    **{f"/{name}.js": (f"{name}.js", "text/javascript") for name in ("app", "audience", "memory", "export", "trace")},
}


MAX_JSON_BODY_BYTES = 1_048_576  # 1 MiB request cap
SESSION_COOKIE_NAME = "evaboot_sid"
_SESSION_ID_RE = re.compile(r"^[a-f0-9]{24}$")
_HTTP_LOGGER = logging.getLogger("evaboot_workbench.http")
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def _unlink_sqlite_with_sidecars(base_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{base_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


class PayloadTooLargeError(ValueError):
    """Raised when a client sends a JSON request exceeding MAX_JSON_BODY_BYTES."""


class BadRequestError(ValueError):
    """Raised when a client sends malformed Content-Length or invalid JSON."""


class WorkbenchAppState:
    def __init__(self, data_dir: Path, model: LocalModelAdapter | None = None) -> None:
        self.lock = threading.RLock()
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.model = model or LocalModelAdapter()
        self.traces = TraceStore(self.data_dir / "traces.sqlite3")
        self.provider = LocalEvabootProviderSimulator(self.data_dir / "provider_sim.sqlite3")
        self.exporter = ExportReviewManager(self.data_dir / "export_jobs.sqlite3", self.provider)
        self.outreach = OutreachMemoryEngine(self.data_dir / "outreach_memory.sqlite3", model=self.model)

        self.leads = load_audience_fixture()
        self.export_fixture = load_export_overlap_fixture()
        self.outreach_fixture = load_outreach_fixture()

        self.exporter.seed_previous_export(
            self.export_fixture["previous_export"], only_if_empty=True
        )
        self.outreach.seed_initial_memory(
            self.outreach_fixture["initial_memory_events"], only_if_empty=True
        )

        self.last_audience_report: dict[str, Any] | None = None
        self.recovered_job_on_boot = self.exporter.get_latest_job() is not None
        self.outreach_runs: list[dict[str, Any]] = self.outreach.list_runs_with_decisions()

    def check_ready(self) -> tuple[bool, dict[str, str]]:
        checks: dict[str, str] = {}
        db_map = {
            "traces": self.traces.db_path,
            "provider": self.provider.db_path,
            "export_jobs": self.exporter.db_path,
            "outreach_memory": self.outreach.db_path,
        }
        all_ok = True
        with self.lock:
            for name, path in db_map.items():
                try:
                    with sqlite3.connect(str(path), timeout=2.0) as conn:
                        conn.execute("SELECT 1").fetchone()
                    checks[name] = "ok"
                except Exception as exc:
                    checks[name] = f"error: {type(exc).__name__}"
                    all_ok = False
        return all_ok, checks

    def reviewed_export(self, action: str, body: dict[str, Any]) -> dict[str, Any] | None:
        job = self.exporter.get_latest_job()
        if action in ("status", "plan"):
            return job
        permitted = {
            "approve": {"DRAFT_PLAN"},
            "resume": {"APPROVED", "SUBMITTING", "PROVIDER_ACCEPTED", "NEEDS_RECONCILIATION", "COMPLETED"},
            "ambiguous": {"APPROVED"},
            "crash_after_ack": {"APPROVED"},
            "reconcile": {"NEEDS_RECONCILIATION"},
            "reset": {"COMPLETED"},
        }
        if not isinstance(action, str) or action not in permitted:
            raise BadRequestError("Unknown export action.")
        if not job or body.get("job_id") != job["job_id"] or body.get("plan_hash") != job["plan_hash"]:
            raise PlanApprovalError("The reviewed plan has changed. Reload and review the current plan.")
        if job["status"] not in permitted[action]:
            raise PlanApprovalError("The export status changed. Reload and review the current step.")
        if action in ("ambiguous", "crash_after_ack") and not job["fresh_count"]:
            raise PlanApprovalError("All leads are cached. There is no provider request to interrupt.")
        return job

    def reset_export(self) -> None:
        for fn in ("provider_sim.sqlite3", "export_jobs.sqlite3"):
            _unlink_sqlite_with_sidecars(self.data_dir / fn)
        self.provider = LocalEvabootProviderSimulator(self.data_dir / "provider_sim.sqlite3")
        self.exporter = ExportReviewManager(self.data_dir / "export_jobs.sqlite3", self.provider)
        self.exporter.seed_previous_export(self.export_fixture["previous_export"])
        self.recovered_job_on_boot = False

    def reset_outreach(self) -> None:
        _unlink_sqlite_with_sidecars(self.data_dir / "outreach_memory.sqlite3")
        self.outreach = OutreachMemoryEngine(self.data_dir / "outreach_memory.sqlite3", model=self.model)
        self.outreach.seed_initial_memory(self.outreach_fixture["initial_memory_events"])
        self.outreach_runs = []


class SessionStateRegistry:
    """Per-browser-session SQLite isolation with TTL pruning for public hosted demos."""

    def __init__(
        self,
        root_dir: Path,
        *,
        model: LocalModelAdapter,
        ttl_seconds: int = 3600,
        max_sessions: int = 64,
    ) -> None:
        self.root_dir = root_dir / "sessions"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.model = model
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self._lock = threading.RLock()
        self._sessions: dict[str, tuple[WorkbenchAppState, float]] = {}

    def get_or_create(self, raw_sid: str | None) -> tuple[str, WorkbenchAppState, bool]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            if raw_sid and _SESSION_ID_RE.match(raw_sid):
                sid = raw_sid
                if sid in self._sessions:
                    state, _ = self._sessions[sid]
                    self._sessions[sid] = (state, now)
                    return sid, state, False
                session_dir = self.root_dir / sid
                state = WorkbenchAppState(session_dir, model=self.model)
                self._sessions[sid] = (state, now)
                return sid, state, False

            sid = secrets.token_hex(12)
            state = WorkbenchAppState(self.root_dir / sid, model=self.model)
            self._sessions[sid] = (state, now)
            return sid, state, True

    def _prune_locked(self, now: float) -> None:
        expired = [sid for sid, (_st, ts) in self._sessions.items() if now - ts > self.ttl_seconds]
        for sid in expired:
            self._evict_locked(sid)
        while len(self._sessions) >= self.max_sessions:
            oldest_sid = min(self._sessions.items(), key=lambda item: item[1][1])[0]
            self._evict_locked(oldest_sid)

    def _evict_locked(self, sid: str) -> None:
        entry = self._sessions.pop(sid, None)
        if entry is not None:
            shutil.rmtree(entry[0].data_dir, ignore_errors=True)


def create_workbench_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8787,
    data_dir: str | Path | None = None,
    model: LocalModelAdapter | None = None,
    session_isolated: bool = False,
    session_ttl_seconds: int = 3600,
) -> tuple[ThreadingHTTPServer, WorkbenchAppState]:
    work_dir = Path(data_dir) if data_dir else Path(tempfile.mkdtemp(prefix="evaboot-workbench-"))
    state = WorkbenchAppState(work_dir, model=model)
    sessions = (
        SessionStateRegistry(work_dir, model=state.model, ttl_seconds=session_ttl_seconds)
        if session_isolated
        else None
    )

    if os.getenv("EVABOOT_STRUCTURED_LOGS", "1").strip().lower() not in {"0", "false", "no"}:
        if not _HTTP_LOGGER.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(logging.Formatter("%(message)s"))
            _HTTP_LOGGER.addHandler(stream_handler)
        level_name = os.getenv("EVABOOT_LOG_LEVEL", "WARNING").upper()
        _HTTP_LOGGER.setLevel(getattr(logging, level_name, logging.WARNING))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _emit_access_log(
            self,
            *,
            request_id: str,
            method: str,
            path: str,
            status: int,
            started_perf: float,
            session_id: str | None = None,
        ) -> None:
            if not _HTTP_LOGGER.isEnabledFor(logging.INFO):
                return
            record = {
                "event": "http_request",
                "request_id": request_id,
                "method": method,
                "path": path,
                "status": int(status),
                "latency_ms": round((time.perf_counter() - started_perf) * 1000.0, 2),
                "session_id": session_id,
            }
            _HTTP_LOGGER.info(json.dumps(record))

        def _resolve_session_state(self) -> tuple[WorkbenchAppState, str | None, str | None]:
            if sessions is None:
                return state, None, None
            cookie_hdr = self.headers.get("Cookie", "")
            raw_sid = None
            if cookie_hdr:
                jar = SimpleCookie()
                try:
                    jar.load(cookie_hdr)
                    if SESSION_COOKIE_NAME in jar:
                        raw_sid = jar[SESSION_COOKIE_NAME].value
                except Exception:
                    raw_sid = None
            sid, session_state, created = sessions.get_or_create(raw_sid)
            set_cookie = (
                f"{SESSION_COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Lax"
                if created
                else None
            )
            return session_state, sid, set_cookie

        def _send_security_headers(
            self,
            *,
            request_id: str,
            no_store: bool = False,
            set_cookie: str | None = None,
        ) -> None:
            self.send_header("X-Request-Id", request_id)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            if no_store:
                self.send_header("Cache-Control", "no-store")
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)

        def _send_json(
            self,
            payload: dict[str, Any],
            *,
            status: int = HTTPStatus.OK,
            request_id: str,
            set_cookie: str | None = None,
        ) -> int:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers(request_id=request_id, no_store=True, set_cookie=set_cookie)
            self.end_headers()
            self.wfile.write(raw)
            return int(status)

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise BadRequestError("Invalid Content-Length header.") from exc
            if length < 0:
                raise BadRequestError("Negative Content-Length header.")
            if length > MAX_JSON_BODY_BYTES:
                raise PayloadTooLargeError(
                    f"Request body exceeds maximum allowed size of {MAX_JSON_BODY_BYTES} bytes."
                )
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed_body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BadRequestError("Request body must be valid UTF-8 JSON.") from exc
            if not isinstance(parsed_body, dict):
                raise BadRequestError("JSON body must be an object.")
            return parsed_body

        def do_GET(self) -> None:
            started = time.perf_counter()
            request_id = f"req_{uuid.uuid4().hex[:12]}"
            parsed = urlparse(self.path)
            status_code = HTTPStatus.OK
            sid: str | None = None
            try:
                if parsed.path == "/healthz":
                    status_code = self._send_json(
                        {
                            "status": "ok",
                            "service": "evaboot-agentic-workbench",
                            "version": "0.2.0",
                            "session_isolated": session_isolated,
                        },
                        request_id=request_id,
                    )
                    return

                if parsed.path == "/readyz":
                    ready, checks = state.check_ready()
                    status_code = self._send_json(
                        {
                            "status": "ready" if ready else "degraded",
                            "checks": checks,
                        },
                        status=HTTPStatus.OK if ready else HTTPStatus.SERVICE_UNAVAILABLE,
                        request_id=request_id,
                    )
                    return

                req_state, sid, set_cookie = self._resolve_session_state()

                if parsed.path in _ASSETS:
                    filename, mime_type = _ASSETS[parsed.path]
                    body = (_STATIC / filename).read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime_type)
                    self.send_header("Content-Length", str(len(body)))
                    self._send_security_headers(request_id=request_id, no_store=False, set_cookie=set_cookie)
                    self.end_headers()
                    self.wfile.write(body)
                    status_code = HTTPStatus.OK
                    return

                if parsed.path == "/api/status":
                    with req_state.lock:
                        status_code = self._send_json(
                            {
                                "ok": True,
                                "model_backend": req_state.model.active_backend_label,
                                "data_dir": str(req_state.data_dir),
                                "session_isolated": session_isolated,
                            },
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                    return

                if parsed.path == "/api/traces":
                    with req_state.lock:
                        trace_list = req_state.traces.list_traces(limit=20)
                        query = parsed.query
                        selected_id = None
                        if query.startswith("id="):
                            selected_id = query.split("id=", 1)[1]
                        elif trace_list:
                            selected_id = trace_list[0]["trace_id"]
                        detail = req_state.traces.get_trace(selected_id) if selected_id else None
                    status_code = self._send_json(
                        {"traces": trace_list, "latest_detail": detail},
                        request_id=request_id,
                        set_cookie=set_cookie,
                    )
                    return

                status_code = self._send_json(
                    {"error": "Not found", "request_id": request_id},
                    status=HTTPStatus.NOT_FOUND,
                    request_id=request_id,
                    set_cookie=set_cookie,
                )
            except Exception:
                _HTTP_LOGGER.exception("Unhandled GET error request_id=%s path=%s", request_id, parsed.path)
                status_code = self._send_json(
                    {"error": "Internal server error", "request_id": request_id},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    request_id=request_id,
                )
            finally:
                self._emit_access_log(
                    request_id=request_id,
                    method="GET",
                    path=parsed.path,
                    status=status_code,
                    started_perf=started,
                    session_id=sid,
                )

        def do_POST(self) -> None:
            started = time.perf_counter()
            request_id = f"req_{uuid.uuid4().hex[:12]}"
            parsed = urlparse(self.path)
            status_code = HTTPStatus.OK
            sid: str | None = None
            set_cookie: str | None = None
            try:
                body = self._read_json()
                req_state, sid, set_cookie = self._resolve_session_state()

                with req_state.lock:
                    if parsed.path == "/api/audience":
                        try:
                            policy = replay_policy(body)
                            baseline = replay_policy(body["baseline"]) if "baseline" in body else None
                        except ValueError as exc:
                            raise BadRequestError(str(exc)) from exc
                        previous = req_state.last_audience_report
                        if baseline:
                            previous = evaluate_policy_suite(baseline, req_state.leads, model=req_state.model)
                        tid = req_state.traces.start_trace(
                            f"audience_policy:{policy.version_label}",
                            metadata={"max_employees": policy.max_employees, "scoring": "deterministic"},
                        )
                        report = evaluate_policy_suite(
                            policy, req_state.leads, model=req_state.model, trace_store=req_state.traces, trace_id=tid
                        )
                        diff = (
                            compare_policy_replays(previous, report)
                            if previous and previous["policy"] != report["policy"]
                            else None
                        )
                        req_state.last_audience_report = report
                        req_state.traces.finish_trace(tid, status="OK", outcome=report["release_gate"])
                        status_code = self._send_json(
                            {"report": report, "diff": diff, "trace_id": tid},
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    if parsed.path == "/api/export":
                        action = body.get("action", "status")
                        job_snap = req_state.reviewed_export(action, body)
                        target_job_id = job_snap["job_id"] if job_snap else None
                        event_msg = ""
                        if action == "reset":
                            req_state.reset_export()
                            target_job_id = None
                            event_msg = "Export demo reset to the original six cached leads."
                        elif action == "status" and target_job_id and req_state.recovered_job_on_boot:
                            if job_snap and job_snap["status"] in ("PROVIDER_ACCEPTED", "NEEDS_RECONCILIATION"):
                                event_msg = (
                                    f"Recovered persisted job '{target_job_id}' from SQLite after restart "
                                    f"(status: {job_snap['status']}). Click Resume/Reconcile without creating a new plan."
                                )
                        elif action == "plan":
                            if job_snap and job_snap["status"] in ("SUBMITTING", "PROVIDER_ACCEPTED", "NEEDS_RECONCILIATION"):
                                raise PlanApprovalError("Resume or reconcile this export before creating another.")
                            req_state.recovered_job_on_boot = False
                            tid = req_state.traces.start_trace("export_plan_review")
                            plan = req_state.exporter.create_export_plan(
                                search_name=req_state.export_fixture["proposed_search"]["search_name"],
                                side_effect_list_name=req_state.export_fixture["proposed_search"]["side_effect_list_name"],
                                filters=req_state.export_fixture["proposed_search"]["filters"],
                                proposed_leads=req_state.export_fixture["proposed_search"]["leads"],
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            target_job_id = plan["job_id"]
                            req_state.traces.finish_trace(tid, status="OK", outcome={"plan_hash": plan["plan_hash"]})
                            event_msg = "Plan created. Review overlap and estimated credits, then click Approve Plan."
                        elif action == "approve" and target_job_id:
                            req_state.exporter.approve_plan(target_job_id, body["plan_hash"])
                            event_msg = "Approved the exact plan you reviewed."
                        elif action == "crash_after_ack" and target_job_id:
                            tid = req_state.traces.start_trace("export_submit_interrupted")
                            try:
                                req_state.exporter.execute_or_resume_job(
                                    target_job_id,
                                    simulate_client_crash_after_ack=True,
                                    trace_store=req_state.traces,
                                    trace_id=tid,
                                )
                            except ClientInterruptedAfterAckError as exc:
                                event_msg = str(exc)
                            req_state.traces.finish_trace(tid, status="WARNING", outcome={"interrupted": True})
                        elif action == "resume" and target_job_id:
                            tid = req_state.traces.start_trace("export_resume_job")
                            done = req_state.exporter.execute_or_resume_job(
                                target_job_id, trace_store=req_state.traces, trace_id=tid
                            )
                            req_state.recovered_job_on_boot = False
                            req_state.traces.finish_trace(tid, status="OK", outcome={"status": done["status"]})
                            if done["status"] == "NEEDS_RECONCILIATION":
                                event_msg = (
                                    "Provider outcome is still unconfirmed — held in NEEDS_RECONCILIATION. "
                                    "Restore provider and click Reconcile."
                                )
                            elif not done["fresh_count"]:
                                event_msg = "Reused all cached leads. No provider request or new charge."
                            elif job_snap["status"] == "COMPLETED":
                                event_msg = "Already complete. No new list or charge."
                            else:
                                event_msg = "Export complete. One provider list and one charge for this job."
                        elif action == "ambiguous" and target_job_id:
                            tid = req_state.traces.start_trace("export_ambiguous_drop")
                            res = req_state.exporter.execute_or_resume_job(
                                target_job_id,
                                simulate_ambiguous_network_drop=True,
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.traces.finish_trace(tid, status="WARNING", outcome={"status": res["status"]})
                            event_msg = "Transport dropped before ACK and provider is unreachable -> NEEDS_RECONCILIATION."
                        elif action == "reconcile" and target_job_id:
                            req_state.provider.reachable = True
                            tid = req_state.traces.start_trace("export_reconcile")
                            res = req_state.exporter.execute_or_resume_job(
                                target_job_id, trace_store=req_state.traces, trace_id=tid
                            )
                            req_state.recovered_job_on_boot = False
                            req_state.traces.finish_trace(tid, status="OK", outcome={"status": res["status"]})
                            event_msg = "Provider reachable again — reconciled by idempotency_key with 0 duplicate lists."

                        job_out = req_state.exporter.get_job(target_job_id) if target_job_id else None
                        status_code = self._send_json(
                            {
                                "job": job_out,
                                "jobs": req_state.exporter.list_jobs(limit=10),
                                "provider_ledger": req_state.provider.inspect_ledger(),
                                "event_message": event_msg,
                            },
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    if parsed.path == "/api/outreach":
                        action = body.get("action", "status")
                        if action == "reset":
                            req_state.reset_outreach()
                        elif action == "run1":
                            tid = req_state.traces.start_trace("outreach_run_1")
                            r1 = req_state.outreach.run_outreach_batch(
                                run_label="run_1_initial",
                                sender_teammate=req_state.outreach_fixture["sender_teammate"],
                                contacts=req_state.outreach_fixture["run_1_contacts"],
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.outreach_runs.append(r1)
                            req_state.traces.finish_trace(tid, status="OK", outcome=r1["summary"])
                        elif action == "run2":
                            tid = req_state.traces.start_trace("outreach_run_2")
                            r2 = req_state.outreach.run_outreach_batch(
                                run_label="run_2_memory_applied",
                                sender_teammate=req_state.outreach_fixture["sender_teammate"],
                                contacts=req_state.outreach_fixture["run_2_contacts"],
                                trace_store=req_state.traces,
                                trace_id=tid,
                            )
                            req_state.outreach_runs.append(r2)
                            req_state.traces.finish_trace(tid, status="OK", outcome=r2["summary"])

                        status_code = self._send_json(
                            {
                                "runs": req_state.outreach_runs,
                                "memory_state": req_state.outreach.inspect_memory_state(),
                            },
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    if parsed.path == "/api/run-complete-demo":
                        sub_dir = req_state.data_dir / "complete_demo_run"
                        if sub_dir.exists():
                            shutil.rmtree(sub_dir)
                        demo_out = run_complete_traced_demo(
                            sub_dir, model=req_state.model, trace_store=req_state.traces
                        )
                        status_code = self._send_json(
                            {"ok": True, "model_backend": demo_out["model_backend"], "trace_id": demo_out["trace_id"]},
                            request_id=request_id,
                            set_cookie=set_cookie,
                        )
                        return

                    status_code = self._send_json(
                        {"error": "Not found", "request_id": request_id},
                        status=HTTPStatus.NOT_FOUND,
                        request_id=request_id,
                        set_cookie=set_cookie,
                    )
            except PlanApprovalError as exc:
                status_code = self._send_json(
                    {"error": str(exc), "request_id": request_id},
                    status=HTTPStatus.CONFLICT,
                    request_id=request_id,
                    set_cookie=set_cookie,
                )
            except PayloadTooLargeError as exc:
                status_code = self._send_json(
                    {"error": str(exc), "request_id": request_id},
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    request_id=request_id,
                )
            except BadRequestError as exc:
                status_code = self._send_json(
                    {"error": str(exc), "request_id": request_id},
                    status=HTTPStatus.BAD_REQUEST,
                    request_id=request_id,
                )
            except Exception:
                _HTTP_LOGGER.exception("Unhandled POST error request_id=%s path=%s", request_id, parsed.path)
                status_code = self._send_json(
                    {"error": "Internal server error", "request_id": request_id},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                    request_id=request_id,
                )
            finally:
                self._emit_access_log(
                    request_id=request_id,
                    method="POST",
                    path=parsed.path,
                    status=status_code,
                    started_perf=started,
                    session_id=sid,
                )

    server = ThreadingHTTPServer((host, port), Handler)
    return server, state
