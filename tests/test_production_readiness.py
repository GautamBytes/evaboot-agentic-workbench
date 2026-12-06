"""Production-readiness tests: packaging, Protocol contracts, CI eval-gate, HTTP hardening, and session isolation."""

from __future__ import annotations

import concurrent.futures
import json
import threading
import urllib.error
import urllib.request
from importlib import resources
from pathlib import Path

from evaboot_workbench.cli import main as cli_main, run_eval_gate
from evaboot_workbench.contracts import (
    ExportProviderProtocol,
    ModelAdapterProtocol,
    TraceStoreProtocol,
)
from evaboot_workbench.export_resume import LocalEvabootProviderSimulator
from evaboot_workbench.model_adapter import LocalModelAdapter
from evaboot_workbench.observability import (
    LangfuseHttpExporter,
    TraceStore,
    build_langfuse_ingestion_batch,
)
from evaboot_workbench.web_app import MAX_JSON_BODY_BYTES, SESSION_COOKIE_NAME, create_workbench_server


def test_packaged_fixtures_match_repo_fixtures_and_contracts_hold(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    for name in ("audience_leads.json", "export_overlap_leads.json", "outreach_batch.json"):
        repo_text = (repo_root / "fixtures" / name).read_text(encoding="utf-8")
        pkg_text = resources.files("evaboot_workbench.fixtures").joinpath(name).read_text(encoding="utf-8")
        assert json.loads(pkg_text) == json.loads(repo_text)

    assert isinstance(LocalModelAdapter(), ModelAdapterProtocol)
    assert isinstance(LocalEvabootProviderSimulator(tmp_path / "p.sqlite3"), ExportProviderProtocol)
    assert isinstance(TraceStore(tmp_path / "t.sqlite3"), TraceStoreProtocol)


def test_ci_eval_gate_passes_strict_suite_and_blocks_bad_policies(capsys):
    strict_code, strict_payload = run_eval_gate(strict_suite=True)
    assert strict_code == 0
    assert strict_payload["passed"] is True
    assert strict_payload["checks"] == {
        "v0_blocks_over_cap_regression": True,
        "v1_passes_release_gate": True,
        "v2_blocks_revops_segment_drop": True,
    }

    assert run_eval_gate(policy_version="v1_hard_rules_first")[0] == 0
    assert run_eval_gate(policy_version="v0_naive_prompt_only")[0] == 2
    assert run_eval_gate(policy_version="v2_overtight_drops_revops")[0] == 2

    assert cli_main(["eval-gate", "--strict-suite"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True


def test_langfuse_ingestion_batch_and_offline_default_safety(tmp_path, monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)

    store = TraceStore(tmp_path / "traces.sqlite3")
    tid = store.start_trace("prod_trace_check", session_id="sess_1")
    with store.observe(tid, "hard_rule_check", obs_type="span", input_data={"emp": 4155}) as h:
        h.output = {"verdict": "REJECT"}
    with store.observe(tid, "model_draft", obs_type="generation", model="local_deterministic_adapter") as h:
        h.output = {"draft": "hello"}
    store.record_score(tid, "hard_size_escapes", 0.0, comment="zero over-cap escapes")
    store.finish_trace(tid, status="OK", outcome={"passed": True})

    exported = store.get_trace(tid)
    assert exported is not None
    batch = build_langfuse_ingestion_batch(exported)
    event_types = [evt["type"] for evt in batch["batch"]]
    assert event_types == ["trace-create", "span-create", "generation-create", "score-create"]

    exporter = LangfuseHttpExporter()
    assert exporter.enabled is False
    result = exporter.send_trace(exported)
    assert result["sent"] is False
    assert result["reason"] == "langfuse_credentials_not_configured"
    assert result["events"] == 4


def test_http_server_health_security_headers_limits_and_concurrency(tmp_path):
    server, _state = create_workbench_server(host="127.0.0.1", port=0, data_dir=tmp_path / "hardened")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            assert resp.headers.get("Content-Security-Policy")
            assert resp.headers.get("X-Request-Id", "").startswith("req_")
            health = json.loads(resp.read().decode("utf-8"))
            assert health["status"] == "ok"

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=5) as resp:
            assert resp.status == 200
            ready = json.loads(resp.read().decode("utf-8"))
            assert ready["status"] == "ready"
            assert ready["checks"] == {
                "traces": "ok",
                "provider": "ok",
                "export_jobs": "ok",
                "outreach_memory": "ok",
            }

        # Malformed JSON -> 400
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/audience",
            data=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_req, timeout=5)
            raise AssertionError("Expected HTTP 400 for malformed JSON")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # Oversized Content-Length -> 413
        big_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/audience",
            data=b"x" * 16,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(MAX_JSON_BODY_BYTES + 100),
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(big_req, timeout=5)
            raise AssertionError("Expected HTTP 413 for oversized payload")
        except urllib.error.HTTPError as exc:
            assert exc.code == 413

        # Concurrent POSTs under ThreadingHTTPServer lock cleanly
        def _hit_audience(idx: int) -> bool:
            version = "v1_hard_rules_first" if idx % 2 == 0 else "v2_overtight_drops_revops"
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/audience",
                data=json.dumps({"version": version}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return resp.status == 200 and "report" in data

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_hit_audience, range(12)))
        assert all(results)
    finally:
        server.shutdown()
        server.server_close()


def test_http_server_session_isolation_separates_visitors_and_blocks_traversal(tmp_path):
    server, _state = create_workbench_server(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path / "isolated",
        session_isolated=True,
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def _post(path: str, body: dict, cookie: str | None = None) -> tuple[dict, str | None]:
            headers = {"Content-Type": "application/json"}
            if cookie:
                headers["Cookie"] = cookie
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                set_cookie = resp.headers.get("Set-Cookie")
                return json.loads(resp.read().decode("utf-8")), set_cookie

        # Visitor A creates an export plan
        plan_a, set_cookie_a = _post("/api/export", {"action": "plan"})
        assert plan_a["job"] is not None
        assert set_cookie_a is not None
        assert "HttpOnly" in set_cookie_a and "SameSite=Lax" in set_cookie_a
        cookie_a = set_cookie_a.split(";", 1)[0]

        # Visitor B (no cookie) must NOT see Visitor A's job
        status_b, set_cookie_b = _post("/api/export", {"action": "status"})
        assert status_b["job"] is None
        assert set_cookie_b is not None
        cookie_b = set_cookie_b.split(";", 1)[0]
        assert cookie_a != cookie_b

        # Visitor A returning with cookie_a still sees their exact job
        status_a, set_cookie_a2 = _post("/api/export", {"action": "status"}, cookie=cookie_a)
        assert set_cookie_a2 is None
        assert status_a["job"]["job_id"] == plan_a["job"]["job_id"]

        # Path-traversal cookie is rejected and replaced with a fresh safe hex cookie
        _, set_cookie_bad = _post(
            "/api/export",
            {"action": "status"},
            cookie=f"{SESSION_COOKIE_NAME}=../../etc/passwd",
        )
        assert set_cookie_bad is not None
        new_sid = set_cookie_bad.split(";", 1)[0].split("=", 1)[1]
        assert len(new_sid) == 24 and all(c in "0123456789abcdef" for c in new_sid)
    finally:
        server.shutdown()
        server.server_close()
