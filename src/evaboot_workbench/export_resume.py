"""Part 2: Export Review & Resume.

Sits between an MCP agent proposing a Sales Navigator export and execution:
- Shows exact filters, known overlap with previous exports, reusable vs. fresh leads,
  estimated credits (strictly separated from recorded charges), and side-effect list changes.
- Binds approval to the SHA-256 plan hash.
- Persists durable job state in SQLite so an interrupted client resumes the acknowledged
  provider job without creating a duplicate list or charging twice.
- Transitions to NEEDS_RECONCILIATION when provider acceptance cannot be confirmed.

Note on Evaboot docs: Evaboot documents duplicate-list creation risk when retrying slow
search-to-list jobs and separate credit charges when overlapping leads are exported twice
across independent exports.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .contracts import ExportProviderProtocol
from .fixtures_loader import load_bundled_json_fixture
from .observability import TraceStore, utc_now_iso


class PlanApprovalError(RuntimeError):
    """Raised when execution is attempted without matching approved plan hash."""


class ClientInterruptedAfterAckError(RuntimeError):
    """Simulated client interruption immediately after provider accepted the job."""


class ProviderUnreachableError(RuntimeError):
    """Simulated transport outage preventing confirmation of provider job outcome."""


def load_export_overlap_fixture(fixture_path: Path | None = None) -> dict[str, Any]:
    return dict(load_bundled_json_fixture("export_overlap_leads.json", fixture_path=fixture_path))


def normalize_linkedin_url(url: str) -> str:
    return url.strip().lower().rstrip("/")


def compute_plan_hash(plan_payload: dict[str, Any]) -> str:
    canonical = json.dumps(plan_payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class LocalEvabootProviderSimulator:
    """Durable local simulator of Evaboot's search-to-list & credit billing ledger."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def reachable(self) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM provider_meta WHERE key = 'reachable'"
            ).fetchone()
        return True if row is None else row["value"] == "1"

    @reachable.setter
    def reachable(self, value: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO provider_meta (key, value) VALUES ('reachable', ?)",
                ("1" if value else "0",),
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS provider_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS provider_lists (
                    list_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    list_name TEXT NOT NULL,
                    lead_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS provider_jobs (
                    provider_job_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    list_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    fresh_leads_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS provider_charges (
                    charge_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    provider_job_id TEXT NOT NULL,
                    credits_charged INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )

    def submit_search_to_list(
        self,
        *,
        idempotency_key: str,
        list_name: str,
        fresh_leads_count: int,
    ) -> dict[str, Any]:
        if not self.reachable:
            raise ProviderUnreachableError("Provider simulator is temporarily unreachable.")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM provider_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return {
                    "provider_job_id": existing["provider_job_id"],
                    "list_id": existing["list_id"],
                    "status": existing["status"],
                    "reused_existing_job": True,
                }

            now = utc_now_iso()
            list_id = f"snlist_{uuid.uuid4().hex[:8]}"
            provider_job_id = f"pjob_{uuid.uuid4().hex[:8]}"
            charge_id = f"chg_{uuid.uuid4().hex[:8]}"

            conn.execute(
                """
                INSERT INTO provider_lists (list_id, idempotency_key, list_name, lead_count, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (list_id, idempotency_key, list_name, fresh_leads_count, now),
            )
            conn.execute(
                """
                INSERT INTO provider_jobs (provider_job_id, idempotency_key, list_id, status, fresh_leads_count, created_at)
                VALUES (?, ?, ?, 'ACCEPTED', ?, ?)
                """,
                (provider_job_id, idempotency_key, list_id, fresh_leads_count, now),
            )
            conn.execute(
                """
                INSERT INTO provider_charges (charge_id, idempotency_key, provider_job_id, credits_charged, recorded_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (charge_id, idempotency_key, provider_job_id, fresh_leads_count, now),
            )

        return {
            "provider_job_id": provider_job_id,
            "list_id": list_id,
            "status": "ACCEPTED",
            "reused_existing_job": False,
        }

    def finalize_and_fetch_job(
        self, *, provider_job_id: str | None = None, idempotency_key: str | None = None
    ) -> dict[str, Any] | None:
        if not self.reachable:
            raise ProviderUnreachableError("Cannot confirm provider job state while unreachable.")

        with self._connect() as conn:
            if provider_job_id:
                row = conn.execute(
                    "SELECT * FROM provider_jobs WHERE provider_job_id = ?",
                    (provider_job_id,),
                ).fetchone()
            elif idempotency_key:
                row = conn.execute(
                    "SELECT * FROM provider_jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
            else:
                return None

            if not row:
                return None

            if row["status"] != "COMPLETED":
                conn.execute(
                    "UPDATE provider_jobs SET status = 'COMPLETED', completed_at = ? WHERE provider_job_id = ?",
                    (utc_now_iso(), row["provider_job_id"]),
                )

            chg = conn.execute(
                "SELECT * FROM provider_charges WHERE provider_job_id = ?",
                (row["provider_job_id"],),
            ).fetchone()
            lst = conn.execute(
                "SELECT * FROM provider_lists WHERE list_id = ?",
                (row["list_id"],),
            ).fetchone()

        return {
            "provider_job_id": row["provider_job_id"],
            "idempotency_key": row["idempotency_key"],
            "list_id": row["list_id"],
            "list_name": lst["list_name"] if lst else None,
            "status": "COMPLETED",
            "recorded_charges": int(chg["credits_charged"]) if chg else 0,
            "charge_id": chg["charge_id"] if chg else None,
        }

    def inspect_ledger(self) -> dict[str, Any]:
        with self._connect() as conn:
            lists = [dict(r) for r in conn.execute("SELECT * FROM provider_lists ORDER BY rowid ASC")]
            jobs = [dict(r) for r in conn.execute("SELECT * FROM provider_jobs ORDER BY rowid ASC")]
            charges = [
                dict(r) for r in conn.execute("SELECT * FROM provider_charges ORDER BY rowid ASC")
            ]
        return {
            "list_count": len(lists),
            "job_count": len(jobs),
            "charge_count": len(charges),
            "total_recorded_charges": sum(int(c["credits_charged"]) for c in charges),
            "lists": lists,
            "jobs": jobs,
            "charges": charges,
        }


class ExportReviewManager:
    """Durable client-side Export Review & Resume manager backed by SQLite."""

    def __init__(
        self,
        db_path: str | Path,
        provider: ExportProviderProtocol,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.provider = provider
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS exported_leads_cache (
                    linkedin_url TEXT PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    email TEXT,
                    email_status TEXT,
                    source_export_id TEXT NOT NULL,
                    exported_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS export_jobs (
                    job_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    search_name TEXT NOT NULL,
                    side_effect_list_name TEXT NOT NULL,
                    filters_json TEXT NOT NULL,
                    reusable_leads_json TEXT NOT NULL,
                    fresh_leads_json TEXT NOT NULL,
                    estimated_credits INTEGER NOT NULL,
                    independent_export_would_charge INTEGER NOT NULL,
                    recorded_charges INTEGER,
                    plan_hash TEXT NOT NULL,
                    approved_plan_hash TEXT,
                    status TEXT NOT NULL,
                    provider_job_id TEXT,
                    provider_list_id TEXT,
                    reconciliation_note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def seed_previous_export(self, previous_export: dict[str, Any], *, only_if_empty: bool = False) -> int:
        export_id = str(previous_export["export_id"])
        now = utc_now_iso()
        count = 0
        with self._connect() as conn:
            if only_if_empty:
                existing = conn.execute("SELECT COUNT(*) AS c FROM exported_leads_cache").fetchone()
                if existing and int(existing["c"]) > 0:
                    return 0
            for lead in previous_export["leads"]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO exported_leads_cache
                    (linkedin_url, full_name, title, company, email, email_status, source_export_id, exported_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        normalize_linkedin_url(lead["linkedin_url"]),
                        lead["full_name"],
                        lead["title"],
                        lead["company"],
                        lead.get("email"),
                        lead.get("email_status"),
                        export_id,
                        now,
                    ),
                )
                count += 1
        return count

    def get_latest_job(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT job_id FROM export_jobs ORDER BY updated_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return self.get_job(str(row["job_id"]))

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id FROM export_jobs ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            job = self.get_job(str(row["job_id"]))
            if job:
                out.append(job)
        return out

    def create_export_plan(
        self,
        *,
        search_name: str,
        side_effect_list_name: str,
        filters: dict[str, Any],
        proposed_leads: list[dict[str, Any]],
        trace_store: TraceStore | None = None,
        trace_id: str | None = None,
        parent_obs_id: str | None = None,
    ) -> dict[str, Any]:
        ctx = (
            trace_store.observe(
                trace_id,
                "export_review:plan_overlap",
                obs_type="tool",
                parent_obs_id=parent_obs_id,
                input_data={"search_name": search_name, "proposed_lead_count": len(proposed_leads)},
            )
            if trace_store and trace_id
            else None
        )
        handle = ctx.__enter__() if ctx else None
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                pending = conn.execute(
                    "SELECT 1 FROM export_jobs WHERE status IN "
                    "('SUBMITTING', 'PROVIDER_ACCEPTED', 'NEEDS_RECONCILIATION') LIMIT 1"
                ).fetchone()
                if pending:
                    raise PlanApprovalError("Resume or reconcile the current export before creating another.")
                conn.execute(
                    "UPDATE export_jobs SET status = 'SUPERSEDED' "
                    "WHERE status IN ('DRAFT_PLAN', 'APPROVED')"
                )
                cached = {
                    row["linkedin_url"]: dict(row)
                    for row in conn.execute("SELECT * FROM exported_leads_cache").fetchall()
                }

                reusable: list[dict[str, Any]] = []
                fresh: list[dict[str, Any]] = []
                seen: set[str] = set()
                for lead in proposed_leads:
                    norm = normalize_linkedin_url(lead["linkedin_url"])
                    if norm in seen:
                        continue
                    seen.add(norm)
                    if norm in cached:
                        reusable.append(
                            {
                                "linkedin_url": norm,
                                "full_name": lead["full_name"],
                                "company": lead["company"],
                                "reused_from_export": cached[norm]["source_export_id"],
                                "cached_email": cached[norm]["email"],
                            }
                        )
                    else:
                        fresh.append(
                            {
                                "linkedin_url": norm,
                                "full_name": lead["full_name"],
                                "title": lead.get("title", ""),
                                "company": lead["company"],
                            }
                        )

                estimated_credits = len(fresh)
                independent_would_charge = len(reusable) + len(fresh)
                plan_basis = {
                    "search_name": search_name,
                    "side_effect_list_name": side_effect_list_name,
                    "filters": filters,
                    "reusable_urls": sorted(r["linkedin_url"] for r in reusable),
                    "fresh_urls": sorted(f["linkedin_url"] for f in fresh),
                    "estimated_credits": estimated_credits,
                }
                plan_hash = compute_plan_hash(plan_basis)
                job_id = f"job_{uuid.uuid4().hex[:10]}"
                idempotency_key = f"idem_{plan_hash}_{uuid.uuid4().hex[:6]}"
                now = utc_now_iso()

                conn.execute(
                    """
                    INSERT INTO export_jobs (
                        job_id, idempotency_key, search_name, side_effect_list_name,
                        filters_json, reusable_leads_json, fresh_leads_json,
                        estimated_credits, independent_export_would_charge, recorded_charges,
                        plan_hash, approved_plan_hash, status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, 'DRAFT_PLAN', ?, ?)
                    """,
                    (
                        job_id,
                        idempotency_key,
                        search_name,
                        side_effect_list_name,
                        json.dumps(filters),
                        json.dumps(reusable),
                        json.dumps(fresh),
                        estimated_credits,
                        independent_would_charge,
                        plan_hash,
                        now,
                        now,
                    ),
                )

            plan = self.get_job(job_id)
            if handle and plan:
                handle.output = {
                    "job_id": job_id,
                    "plan_hash": plan_hash,
                    "reusable_count": len(reusable),
                    "fresh_count": len(fresh),
                    "estimated_credits": estimated_credits,
                    "recorded_charges": None,
                }
            assert plan is not None
            return plan
        finally:
            if ctx:
                ctx.__exit__(None, None, None)

    def approve_plan(self, job_id: str, expected_plan_hash: str) -> dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise PlanApprovalError(f"Export job '{job_id}' not found.")
        if job["plan_hash"] != expected_plan_hash:
            raise PlanApprovalError(
                f"Plan hash mismatch: expected '{expected_plan_hash}', stored '{job['plan_hash']}'."
            )
        with self._connect() as conn:
            changed = conn.execute(
                """
                UPDATE export_jobs
                SET approved_plan_hash = ?, status = 'APPROVED', updated_at = ?
                WHERE job_id = ? AND plan_hash = ? AND status = 'DRAFT_PLAN'
                """,
                (expected_plan_hash, utc_now_iso(), job_id, expected_plan_hash),
            )
            if changed.rowcount != 1:
                raise PlanApprovalError("This plan is no longer awaiting approval.")
        updated = self.get_job(job_id)
        assert updated is not None
        return updated

    def execute_or_resume_job(
        self,
        job_id: str,
        *,
        expected_plan_hash: str | None = None,
        simulate_client_crash_after_ack: bool = False,
        simulate_ambiguous_network_drop: bool = False,
        trace_store: TraceStore | None = None,
        trace_id: str | None = None,
        parent_obs_id: str | None = None,
    ) -> dict[str, Any]:
        job = self.get_job(job_id)
        if not job:
            raise PlanApprovalError(f"Export job '{job_id}' not found.")
        if job["status"] == "SUPERSEDED":
            raise PlanApprovalError("The reviewed plan was replaced. Refresh before continuing.")
        if not job["approved_plan_hash"] or job["approved_plan_hash"] != job["plan_hash"]:
            raise PlanApprovalError("Export plan is not approved or was modified after approval.")
        if expected_plan_hash is not None and expected_plan_hash != job["approved_plan_hash"]:
            raise PlanApprovalError(
                f"Approved plan hash mismatch: caller passed '{expected_plan_hash}', approved '{job['approved_plan_hash']}'."
            )

        ctx = (
            trace_store.observe(
                trace_id,
                f"export_resume:execute_or_resume:{job['status']}",
                obs_type="tool",
                parent_obs_id=parent_obs_id,
                input_data={
                    "job_id": job_id,
                    "current_status": job["status"],
                    "idempotency_key": job["idempotency_key"],
                    "simulate_client_crash_after_ack": simulate_client_crash_after_ack,
                    "simulate_ambiguous_network_drop": simulate_ambiguous_network_drop,
                },
            )
            if trace_store and trace_id
            else None
        )
        handle = ctx.__enter__() if ctx else None
        try:
            # Already completed: return durable record without calling provider again
            if job["status"] == "COMPLETED":
                if handle:
                    handle.output = {"status": "COMPLETED", "resumed": False, "already_completed": True}
                return job

            # Phase 1: Submit to provider ONLY if we don't already have an acknowledged provider_job_id
            # and aren't in an unconfirmed SUBMITTING/NEEDS_RECONCILIATION state.
            if job["status"] == "APPROVED":
                with self._connect() as conn:
                    changed = conn.execute(
                        """
                        UPDATE export_jobs SET
                            status = CASE WHEN estimated_credits = 0 THEN 'COMPLETED' ELSE 'SUBMITTING' END,
                            recorded_charges = CASE WHEN estimated_credits = 0 THEN 0 ELSE NULL END,
                            updated_at = ?
                        WHERE job_id = ? AND status = 'APPROVED' AND approved_plan_hash = plan_hash
                        """,
                        (utc_now_iso(), job_id),
                    )
                    if changed.rowcount != 1:
                        raise PlanApprovalError("The job changed. Reload to see its current status.")

                if not job["fresh_count"]:
                    if handle:
                        handle.output = {"status": "COMPLETED", "recorded_charges": 0, "cache_only": True}
                    completed = self.get_job(job_id)
                    assert completed is not None
                    return completed

                if simulate_ambiguous_network_drop:
                    # Provider accepts the request on its side, then connection drops before client
                    # receives ACK AND provider becomes unreachable for status confirmation.
                    self.provider.submit_search_to_list(
                        idempotency_key=job["idempotency_key"],
                        list_name=job["side_effect_list_name"],
                        fresh_leads_count=job["estimated_credits"],
                    )
                    self.provider.reachable = False
                    note = (
                        "First request may have been accepted by provider before transport drop, "
                        "and status lookup cannot confirm it yet. Refusing to create a second job; "
                        "run Reconcile once provider is reachable."
                    )
                    with self._connect() as conn:
                        conn.execute(
                            """
                            UPDATE export_jobs
                            SET status = 'NEEDS_RECONCILIATION', reconciliation_note = ?, updated_at = ?
                            WHERE job_id = ?
                            """,
                            (note, utc_now_iso(), job_id),
                        )
                    rec_job = self.get_job(job_id)
                    assert rec_job is not None
                    if handle:
                        handle.level = "WARNING"
                        handle.output = {
                            "status": "NEEDS_RECONCILIATION",
                            "recorded_charges": None,
                            "note": note,
                        }
                    return rec_job

                ack = self.provider.submit_search_to_list(
                    idempotency_key=job["idempotency_key"],
                    list_name=job["side_effect_list_name"],
                    fresh_leads_count=job["estimated_credits"],
                )
                with self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE export_jobs
                        SET status = 'PROVIDER_ACCEPTED',
                            provider_job_id = ?,
                            provider_list_id = ?,
                            updated_at = ?
                        WHERE job_id = ?
                        """,
                        (ack["provider_job_id"], ack["list_id"], utc_now_iso(), job_id),
                    )

                if simulate_client_crash_after_ack:
                    if handle:
                        handle.level = "WARNING"
                        handle.output = {
                            "status": "PROVIDER_ACCEPTED",
                            "provider_job_id": ack["provider_job_id"],
                            "client_interrupted": True,
                        }
                    raise ClientInterruptedAfterAckError(
                        f"Client interrupted after provider accepted job '{ack['provider_job_id']}' "
                        f"(list '{ack['list_id']}'). Reopen and resume '{job_id}' safely."
                    )

                job = self.get_job(job_id)
                assert job is not None

            # Phase 2: Resume / reconcile against provider by provider_job_id or idempotency_key
            try:
                provider_state = self.provider.finalize_and_fetch_job(
                    provider_job_id=job["provider_job_id"],
                    idempotency_key=job["idempotency_key"],
                )
            except ProviderUnreachableError as exc:
                note = (
                    f"Cannot confirm outcome with provider ({exc}). Holding in NEEDS_RECONCILIATION "
                    "to prevent creating a duplicate list or second charge."
                )
                with self._connect() as conn:
                    conn.execute(
                        """
                        UPDATE export_jobs
                        SET status = 'NEEDS_RECONCILIATION', reconciliation_note = ?, updated_at = ?
                        WHERE job_id = ?
                        """,
                        (note, utc_now_iso(), job_id),
                    )
                held = self.get_job(job_id)
                assert held is not None
                if handle:
                    handle.level = "WARNING"
                    handle.output = {"status": "NEEDS_RECONCILIATION", "recorded_charges": None}
                return held

            if provider_state is None:
                # Confirmed provider never received the request; safe to submit with same idempotency_key
                ack = self.provider.submit_search_to_list(
                    idempotency_key=job["idempotency_key"],
                    list_name=job["side_effect_list_name"],
                    fresh_leads_count=job["estimated_credits"],
                )
                provider_state = self.provider.finalize_and_fetch_job(
                    provider_job_id=ack["provider_job_id"]
                )
                assert provider_state is not None

            # Persist newly enriched leads into cache and finalize job with exact recorded_charges
            now = utc_now_iso()
            with self._connect() as conn:
                for fresh_lead in job["fresh_leads"]:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO exported_leads_cache
                        (linkedin_url, full_name, title, company, email, email_status, source_export_id, exported_at)
                        VALUES (?, ?, ?, ?, ?, 'valid', ?, ?)
                        """,
                        (
                            fresh_lead["linkedin_url"],
                            fresh_lead["full_name"],
                            fresh_lead.get("title", ""),
                            fresh_lead["company"],
                            f"{fresh_lead['full_name'].split()[0].lower()}@{fresh_lead['company'].lower().replace(' ', '')}.example",
                            provider_state["provider_job_id"],
                            now,
                        ),
                    )
                conn.execute(
                    """
                    UPDATE export_jobs
                    SET status = 'COMPLETED',
                        provider_job_id = ?,
                        provider_list_id = ?,
                        recorded_charges = ?,
                        reconciliation_note = '',
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        provider_state["provider_job_id"],
                        provider_state["list_id"],
                        provider_state["recorded_charges"],
                        now,
                        job_id,
                    ),
                )

            completed = self.get_job(job_id)
            assert completed is not None
            if handle:
                handle.output = {
                    "status": "COMPLETED",
                    "provider_job_id": completed["provider_job_id"],
                    "provider_list_id": completed["provider_list_id"],
                    "estimated_credits": completed["estimated_credits"],
                    "recorded_charges": completed["recorded_charges"],
                }
            if trace_store and trace_id:
                ledger = self.provider.inspect_ledger()
                key = completed["idempotency_key"]
                list_count = sum(entry["idempotency_key"] == key for entry in ledger["lists"])
                charges = [entry for entry in ledger["charges"] if entry["idempotency_key"] == key]
                trace_store.record_score(
                    trace_id,
                    "export.no_duplicate_list_or_double_charge",
                    float(list_count == 1 and len(charges) == 1),
                    data_type="BOOLEAN",
                    comment=(
                        f"lists={list_count}, charges={len(charges)}, "
                        f"recorded_credits={completed['recorded_charges']} (reused {len(completed['reusable_leads'])} leads)"
                    ),
                )
            return completed
        finally:
            if ctx:
                ctx.__exit__(None, None, None)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM export_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            return None
        reusable = json.loads(row["reusable_leads_json"])
        fresh = json.loads(row["fresh_leads_json"])
        return {
            "job_id": row["job_id"],
            "idempotency_key": row["idempotency_key"],
            "search_name": row["search_name"],
            "side_effect_list_name": row["side_effect_list_name"],
            "filters": json.loads(row["filters_json"]),
            "reusable_leads": reusable,
            "fresh_leads": fresh,
            "reusable_count": len(reusable),
            "fresh_count": len(fresh),
            "estimated_credits": int(row["estimated_credits"]),
            "independent_export_would_charge": int(row["independent_export_would_charge"]),
            "credits_saved_by_reuse": int(row["independent_export_would_charge"])
            - int(row["estimated_credits"]),
            "recorded_charges": row["recorded_charges"],
            "plan_hash": row["plan_hash"],
            "approved_plan_hash": row["approved_plan_hash"],
            "status": row["status"],
            "provider_job_id": row["provider_job_id"],
            "provider_list_id": row["provider_list_id"],
            "reconciliation_note": row["reconciliation_note"],
            "evaboot_doc_note": (
                "Evaboot documents duplicate-list creation risk when retrying slow search-to-list jobs "
                "and separate credit charges when leads are exported twice across independent exports."
            ),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
