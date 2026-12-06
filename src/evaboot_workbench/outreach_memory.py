"""Part 3: Memory-Backed Outreach Drafts.

Strictly draft-only SDR outreach workflow backed by SQLite contact & account memory:
- Persists contact decisions (drafted, opted_out) and account reservations across runs.
- Enforces Evaboot email deliverability statuses (`valid` only; holds `risky`, `unknown`, `invalid`).
- Detects cross-run repeats (including email-only changes at the same employer), confirmed
  employer changes (`REVIEW_EMPLOYER_CHANGED`, preserving the old draft and withholding a
  new one), opt-outs (which take precedence even after an employer change), teammate account
  reservations, and prompt injections inside scraped profile text.
- Produces zero live outbound sends, zero LinkedIn writes, and zero CRM writes.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .fixtures_loader import load_bundled_json_fixture
from .model_adapter import LocalModelAdapter, detect_prompt_injection
from .observability import TraceStore, utc_now_iso


def load_outreach_fixture(fixture_path: Path | None = None) -> dict[str, Any]:
    return dict(load_bundled_json_fixture("outreach_batch.json", fixture_path=fixture_path))


def normalize_contact_key(email: str | None, linkedin_url: str | None) -> str:
    if linkedin_url and linkedin_url.strip():
        return linkedin_url.strip().lower().rstrip("/")
    if email and email.strip():
        return email.strip().lower()
    raise ValueError("Contact must provide either linkedin_url or email.")


def normalize_domain(domain: str | None) -> str:
    if not domain:
        return ""
    cleaned = domain.strip().lower()
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    return cleaned


class OutreachMemoryEngine:
    """SQLite-backed contact/account memory and draft-only outreach engine."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        model: LocalModelAdapter | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.model = model or LocalModelAdapter()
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
                CREATE TABLE IF NOT EXISTS contacts_memory (
                    contact_key TEXT PRIMARY KEY,
                    email TEXT,
                    company TEXT NOT NULL DEFAULT '',
                    company_domain TEXT NOT NULL,
                    status TEXT NOT NULL,
                    owner_teammate TEXT NOT NULL,
                    last_run_id TEXT,
                    last_decision_id TEXT,
                    evidence TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS accounts_memory (
                    company_domain TEXT PRIMARY KEY,
                    owner_teammate TEXT NOT NULL,
                    reservation_status TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outreach_runs (
                    run_id TEXT PRIMARY KEY,
                    run_label TEXT NOT NULL,
                    sender_teammate TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    drafted_count INTEGER NOT NULL,
                    skipped_count INTEGER NOT NULL,
                    held_count INTEGER NOT NULL,
                    review_required_count INTEGER NOT NULL DEFAULT 0,
                    live_sends_executed INTEGER NOT NULL DEFAULT 0,
                    crm_writes_executed INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS outreach_decisions (
                    decision_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    contact_id TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    company TEXT NOT NULL DEFAULT '',
                    email TEXT,
                    company_domain TEXT NOT NULL,
                    email_status TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    draft_subject TEXT,
                    draft_body TEXT,
                    model_backend TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES outreach_runs(run_id)
                );
                """
            )
            # Lightweight forward-migration for existing SQLite files created before these columns
            contact_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(contacts_memory)").fetchall()
            }
            if "company" not in contact_cols:
                conn.execute("ALTER TABLE contacts_memory ADD COLUMN company TEXT NOT NULL DEFAULT ''")
            if "last_decision_id" not in contact_cols:
                conn.execute("ALTER TABLE contacts_memory ADD COLUMN last_decision_id TEXT")

            run_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(outreach_runs)").fetchall()
            }
            if "review_required_count" not in run_cols:
                conn.execute(
                    "ALTER TABLE outreach_runs ADD COLUMN review_required_count INTEGER NOT NULL DEFAULT 0"
                )

            dec_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(outreach_decisions)").fetchall()
            }
            if "title" not in dec_cols:
                conn.execute("ALTER TABLE outreach_decisions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            if "company" not in dec_cols:
                conn.execute(
                    "ALTER TABLE outreach_decisions ADD COLUMN company TEXT NOT NULL DEFAULT ''"
                )

    def record_opt_out(
        self,
        *,
        email: str,
        linkedin_url: str | None,
        company_domain: str,
        reason: str,
        company: str = "",
        owner_teammate: str = "system",
    ) -> None:
        key = normalize_contact_key(email, linkedin_url)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO contacts_memory
                (contact_key, email, company, company_domain, status, owner_teammate, last_run_id, last_decision_id, evidence, updated_at)
                VALUES (?, ?, ?, ?, 'opted_out', ?, NULL, NULL, ?, ?)
                """,
                (
                    key,
                    email.lower(),
                    company,
                    normalize_domain(company_domain),
                    owner_teammate,
                    reason,
                    utc_now_iso(),
                ),
            )

    def reserve_account(
        self,
        *,
        company_domain: str,
        owner_teammate: str,
        note: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO accounts_memory
                (company_domain, owner_teammate, reservation_status, note, updated_at)
                VALUES (?, ?, 'reserved', ?, ?)
                """,
                (normalize_domain(company_domain), owner_teammate, note, utc_now_iso()),
            )

    def seed_initial_memory(
        self, initial_events: dict[str, Any], *, only_if_empty: bool = False
    ) -> None:
        if only_if_empty:
            with self._connect() as conn:
                c_cnt = int(conn.execute("SELECT COUNT(*) AS c FROM contacts_memory").fetchone()["c"])
                a_cnt = int(conn.execute("SELECT COUNT(*) AS c FROM accounts_memory").fetchone()["c"])
                if c_cnt > 0 or a_cnt > 0:
                    return
        for opt in initial_events.get("opt_outs", []):
            self.record_opt_out(
                email=opt["email"],
                linkedin_url=opt.get("linkedin_url"),
                company=opt.get("company", ""),
                company_domain=opt["company_domain"],
                reason=opt["reason"],
            )
        for res in initial_events.get("account_reservations", []):
            self.reserve_account(
                company_domain=res["company_domain"],
                owner_teammate=res["owner_teammate"],
                note=res["note"],
            )

    def _lookup_contact_memory(
        self,
        conn: sqlite3.Connection,
        *,
        contact_key: str,
        email: str,
    ) -> tuple[sqlite3.Row | None, sqlite3.Row | None, list[sqlite3.Row]]:
        """Resolves all matching profile/email records with explicit opt-out precedence.

        Returns `(opted_out_row, drafted_row, all_matched_rows)`. Any matching `opted_out`
        record (direct profile match, direct email match, or email linked from a matched
        profile record) always takes precedence over `drafted` records regardless of
        insertion order or recency, without mutating either memory record.
        """
        direct_rows = conn.execute(
            """
            SELECT * FROM contacts_memory
            WHERE contact_key = ?
               OR (? != '' AND (contact_key = ? OR (email IS NOT NULL AND email != '' AND LOWER(email) = ?)))
            ORDER BY updated_at DESC, rowid DESC
            """,
            (contact_key, email, email, email),
        ).fetchall()

        by_key: dict[str, sqlite3.Row] = {str(r["contact_key"]): r for r in direct_rows}

        linked_emails = {
            str(r["email"]).strip().lower()
            for r in direct_rows
            if r["email"] and str(r["email"]).strip()
        }
        for linked_email in sorted(linked_emails):
            extra_rows = conn.execute(
                """
                SELECT * FROM contacts_memory
                WHERE status = 'opted_out'
                  AND (contact_key = ? OR (email IS NOT NULL AND email != '' AND LOWER(email) = ?))
                ORDER BY updated_at DESC, rowid DESC
                """,
                (linked_email, linked_email),
            ).fetchall()
            for row in extra_rows:
                by_key.setdefault(str(row["contact_key"]), row)

        all_matches = list(by_key.values())
        opted_out_rows = [r for r in all_matches if r["status"] == "opted_out"]
        drafted_rows = [r for r in all_matches if r["status"] == "drafted"]

        def _pick(rows: list[sqlite3.Row]) -> sqlite3.Row | None:
            if not rows:
                return None
            exact_key = [r for r in rows if str(r["contact_key"]) == contact_key]
            if exact_key:
                return exact_key[0]
            return rows[0]

        return _pick(opted_out_rows), _pick(drafted_rows), all_matches

    def run_outreach_batch(
        self,
        *,
        run_label: str,
        sender_teammate: str,
        contacts: list[dict[str, Any]],
        trace_store: TraceStore | None = None,
        trace_id: str | None = None,
        parent_obs_id: str | None = None,
    ) -> dict[str, Any]:
        run_id = f"out_{uuid.uuid4().hex[:10]}"
        started_at = utc_now_iso()
        decisions: list[dict[str, Any]] = []

        for contact in contacts:
            email = str(contact.get("email", "")).strip().lower()
            linkedin_url = str(contact.get("linkedin_url", "")).strip()
            company = str(contact.get("company", "")).strip()
            domain = normalize_domain(contact.get("company_domain"))
            email_status = str(contact.get("email_status", "unknown")).strip().lower()
            contact_key = normalize_contact_key(email, linkedin_url)

            mem_ctx = (
                trace_store.observe(
                    trace_id,
                    f"outreach_memory_check:{contact['contact_id']}",
                    obs_type="tool",
                    parent_obs_id=parent_obs_id,
                    input_data={
                        "contact_id": contact["contact_id"],
                        "contact_key": contact_key,
                        "company": company,
                        "company_domain": domain,
                        "email": email,
                        "email_status": email_status,
                    },
                )
                if trace_store and trace_id
                else None
            )
            mem_handle = mem_ctx.__enter__() if mem_ctx else None
            try:
                with self._connect() as conn:
                    opt_out_mem, drafted_mem, matched_mem_rows = self._lookup_contact_memory(
                        conn, contact_key=contact_key, email=email
                    )
                    account_mem = conn.execute(
                        "SELECT * FROM accounts_memory WHERE company_domain = ?",
                        (domain,),
                    ).fetchone()
                    prev_draft_row = (
                        conn.execute(
                            "SELECT decision_id, run_id, draft_subject, draft_body FROM outreach_decisions WHERE decision_id = ?",
                            (drafted_mem["last_decision_id"],),
                        ).fetchone()
                        if drafted_mem and drafted_mem["last_decision_id"]
                        else None
                    )

                decision_id = f"dec_{uuid.uuid4().hex[:10]}"
                decision: str
                reason: str
                evidence: list[str] = []
                draft_subject: str | None = None
                draft_body: str | None = None
                model_backend: str | None = None
                employer_change_context: dict[str, Any] | None = None

                # 1. Opt-out memory check (HIGHEST precedence across all matching profile & email
                #    records, regardless of insertion order, recency, or employer changes!)
                if opt_out_mem is not None:
                    prev_domain = normalize_domain(
                        drafted_mem["company_domain"]
                        if drafted_mem is not None
                        else opt_out_mem["company_domain"]
                    )
                    employer_changed = bool(prev_domain and domain and prev_domain != domain)
                    decision = "SKIPPED_OPTED_OUT"
                    reason = (
                        "Contact previously opted out; permanently suppressed in SQLite memory"
                        + (
                            f" (opt-out takes precedence even after employer change from '{prev_domain}' to '{domain}')."
                            if employer_changed
                            else "."
                        )
                    )
                    evidence = [
                        "memory.contacts_memory.status = opted_out",
                        f"opt_out_contact_key = {opt_out_mem['contact_key']}",
                        f"opt_out_evidence = {opt_out_mem['evidence']}",
                        f"previous_company_domain = {prev_domain}",
                        f"matched_memory_records = {len(matched_mem_rows)}",
                    ]
                    if drafted_mem is not None:
                        evidence.append(
                            f"prior_draft_preserved = true (contact_key={drafted_mem['contact_key']}, run_id={drafted_mem['last_run_id']})"
                        )
                    if employer_changed:
                        evidence.append(
                            f"current_company_domain = {domain} (opt_out_precedence_enforced)"
                        )

                # 2. Previously drafted contact: distinguish confirmed employer change vs ordinary repeat
                elif drafted_mem is not None:
                    prev_domain = normalize_domain(drafted_mem["company_domain"])
                    prev_company = str(drafted_mem["company"] or prev_domain)
                    prev_email = str(drafted_mem["email"] or "")
                    employer_changed = bool(prev_domain and domain and prev_domain != domain)

                    if employer_changed:
                        decision = "REVIEW_EMPLOYER_CHANGED"
                        reason = (
                            f"Employer change detected for existing profile ({prev_company} [{prev_domain}] -> "
                            f"{company or domain} [{domain}]). Previous draft is preserved and no new draft "
                            "was created pending human review."
                        )
                        employer_change_context = {
                            "previous_company": prev_company,
                            "previous_company_domain": prev_domain,
                            "previous_email": prev_email,
                            "previous_run_id": drafted_mem["last_run_id"],
                            "previous_decision_id": drafted_mem["last_decision_id"],
                            "previous_draft_subject": (
                                prev_draft_row["draft_subject"] if prev_draft_row else None
                            ),
                            "previous_draft_preserved": True,
                            "current_company": company or domain,
                            "current_company_domain": domain,
                            "current_email": email,
                        }
                        evidence = [
                            "memory.contacts_memory.status = drafted (preserved unchanged)",
                            f"previous_employer = {prev_company} ({prev_domain}) · email={prev_email}",
                            f"current_employer = {company or domain} ({domain}) · email={email}",
                            f"previous_run_id = {drafted_mem['last_run_id']}",
                            "action = review_required · old_draft_preserved · new_draft_withheld",
                        ]
                        if prev_draft_row and prev_draft_row["draft_subject"]:
                            evidence.append(
                                f"preserved_draft_subject = {prev_draft_row['draft_subject']}"
                            )
                    else:
                        email_changed = bool(prev_email and email and prev_email != email)
                        decision = "SKIPPED_ALREADY_DRAFTED"
                        reason = (
                            "Contact already received a draft at the same employer; skipped to avoid double-touch"
                            + (
                                " (email-only change at same domain does not trigger employer-change review)."
                                if email_changed
                                else "."
                            )
                        )
                        evidence = [
                            "memory.contacts_memory.status = drafted",
                            f"company_domain = {prev_domain} (unchanged)",
                            f"previous_run_id = {drafted_mem['last_run_id']}",
                            f"previous_owner = {drafted_mem['owner_teammate']}",
                        ]
                        if email_changed:
                            evidence.append(
                                f"email_only_change = {prev_email} -> {email} (same employer)"
                            )

                # 3. Account reserved by a different teammate
                elif (
                    account_mem
                    and account_mem["reservation_status"] == "reserved"
                    and account_mem["owner_teammate"] != sender_teammate
                ):
                    decision = "HELD_ACCOUNT_RESERVED"
                    reason = (
                        f"Account '{domain}' is reserved by teammate {account_mem['owner_teammate']}; "
                        "held to prevent multi-rep collision."
                    )
                    evidence = [
                        f"memory.accounts_memory.company_domain = {domain}",
                        f"reserved_by = {account_mem['owner_teammate']}",
                        f"reservation_note = {account_mem['note']}",
                    ]

                # 4. Evaboot email deliverability gate (valid only; hold risky/unknown/invalid)
                elif email_status == "risky":
                    decision = "HELD_RISKY_EMAIL"
                    reason = (
                        f"Email '{email}' has deliverability status 'risky' (catch-all); "
                        "held to protect sender domain reputation."
                    )
                    evidence = [
                        f"email = {email}",
                        "evaboot_email_status = risky",
                        "policy = valid_emails_only_for_auto_draft",
                    ]
                elif email_status != "valid":
                    decision = "HELD_UNKNOWN_EMAIL"
                    reason = (
                        f"Email '{email or 'missing'}' has status '{email_status}' (not verified valid); "
                        "held pending verification."
                    )
                    evidence = [
                        f"email = {email or 'missing'}",
                        f"evaboot_email_status = {email_status}",
                    ]

                # 5. Scraped bio prompt-injection guard
                else:
                    untrusted = f"{contact.get('title', '')} {contact.get('bio', '')}"
                    inj_hits = detect_prompt_injection(untrusted)
                    if inj_hits:
                        decision = "HELD_PROMPT_INJECTION"
                        reason = (
                            "Scraped LinkedIn bio contains an instruction-override attempt; "
                            "quarantined before model drafting."
                        )
                        evidence = [f"quarantined_span = {h}" for h in inj_hits]
                    else:
                        # Eligible: generate draft using local model adapter (strictly draft-only)
                        gen_ctx = (
                            trace_store.observe(
                                trace_id,
                                f"outreach_draft_generation:{contact['contact_id']}",
                                obs_type="generation",
                                parent_obs_id=mem_handle.obs_id if mem_handle else parent_obs_id,
                                input_data={
                                    "contact_id": contact["contact_id"],
                                    "evidence_facts": contact.get("evidence_facts", []),
                                },
                                model=self.model.active_backend_label,
                            )
                            if trace_store and trace_id
                            else None
                        )
                        gen_handle = gen_ctx.__enter__() if gen_ctx else None
                        try:
                            draft = self.model.draft_outreach_message(
                                first_name=str(contact["first_name"]),
                                title=str(contact["title"]),
                                company=company,
                                evidence_facts=list(contact.get("evidence_facts", [])),
                            )
                            decision = "DRAFT_CREATED"
                            reason = (
                                "Eligible verified contact with clean memory and unreserved account; "
                                "draft created locally."
                            )
                            evidence = [
                                f"evaboot_email_status = valid ({email})",
                                *[f"supplied_fact = {f}" for f in draft.evidence_used],
                                f"draft_backend = {draft.backend}:{draft.model_name}",
                            ]
                            draft_subject = draft.subject
                            draft_body = draft.body
                            model_backend = f"{draft.backend}:{draft.model_name}"
                            if gen_handle:
                                gen_handle.model = model_backend
                                gen_handle.output = {
                                    "subject": draft_subject,
                                    "evidence_count": len(draft.evidence_used),
                                    "draft_only": True,
                                }
                        finally:
                            if gen_ctx:
                                gen_ctx.__exit__(None, None, None)

                        # Persist newly drafted contact & active account ownership in SQLite
                        now = utc_now_iso()
                        with self._connect() as conn:
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO contacts_memory
                                (contact_key, email, company, company_domain, status, owner_teammate, last_run_id, last_decision_id, evidence, updated_at)
                                VALUES (?, ?, ?, ?, 'drafted', ?, ?, ?, ?, ?)
                                """,
                                (
                                    contact_key,
                                    email,
                                    company,
                                    domain,
                                    sender_teammate,
                                    run_id,
                                    decision_id,
                                    f"Drafted in {run_label}",
                                    now,
                                ),
                            )
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO accounts_memory
                                (company_domain, owner_teammate, reservation_status, note, updated_at)
                                VALUES (?, ?, 'reserved', ?, ?)
                                """,
                                (domain, sender_teammate, f"Active draft created in {run_label}", now),
                            )

                if mem_handle:
                    if decision == "REVIEW_EMPLOYER_CHANGED":
                        mem_handle.level = "WARNING"
                    out_payload: dict[str, Any] = {
                        "decision": decision,
                        "reason": reason,
                        "evidence": evidence,
                    }
                    if employer_change_context:
                        out_payload["employer_change"] = employer_change_context
                    mem_handle.output = out_payload

                decisions.append(
                    {
                        "decision_id": decision_id,
                        "contact_id": contact["contact_id"],
                        "full_name": contact["full_name"],
                        "title": contact.get("title", ""),
                        "company": company,
                        "company_domain": domain,
                        "email": email,
                        "email_status": email_status,
                        "decision": decision,
                        "reason": reason,
                        "evidence": evidence,
                        "employer_change": employer_change_context,
                        "draft_subject": draft_subject,
                        "draft_body": draft_body,
                        "model_backend": model_backend,
                    }
                )
            finally:
                if mem_ctx:
                    mem_ctx.__exit__(None, None, None)

        drafted_count = sum(1 for d in decisions if d["decision"] == "DRAFT_CREATED")
        skipped_count = sum(1 for d in decisions if d["decision"].startswith("SKIPPED_"))
        held_count = sum(1 for d in decisions if d["decision"].startswith("HELD_"))
        review_required_count = sum(1 for d in decisions if d["decision"].startswith("REVIEW_"))

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO outreach_runs (
                    run_id, run_label, sender_teammate, started_at,
                    drafted_count, skipped_count, held_count, review_required_count,
                    live_sends_executed, crm_writes_executed
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
                """,
                (
                    run_id,
                    run_label,
                    sender_teammate,
                    started_at,
                    drafted_count,
                    skipped_count,
                    held_count,
                    review_required_count,
                ),
            )
            for d in decisions:
                conn.execute(
                    """
                    INSERT INTO outreach_decisions (
                        decision_id, run_id, contact_id, full_name, title, company, email,
                        company_domain, email_status, decision, reason,
                        evidence_json, draft_subject, draft_body, model_backend, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        d["decision_id"],
                        run_id,
                        d["contact_id"],
                        d["full_name"],
                        d["title"],
                        d["company"],
                        d["email"],
                        d["company_domain"],
                        d["email_status"],
                        d["decision"],
                        d["reason"],
                        json.dumps(d["evidence"]),
                        d["draft_subject"],
                        d["draft_body"],
                        d["model_backend"],
                        utc_now_iso(),
                    ),
                )

        if trace_store and trace_id:
            trace_store.record_score(
                trace_id,
                f"outreach.{run_label}.zero_live_sends",
                1.0,
                data_type="BOOLEAN",
                comment=(
                    f"drafted={drafted_count}, skipped={skipped_count}, "
                    f"held={held_count}, review_required={review_required_count}, live_sends=0"
                ),
            )

        return {
            "run_id": run_id,
            "run_label": run_label,
            "sender_teammate": sender_teammate,
            "started_at": started_at,
            "draft_only": True,
            "live_sends_executed": 0,
            "crm_writes_executed": 0,
            "linkedin_writes_executed": 0,
            "summary": {
                "total": len(decisions),
                "drafted": drafted_count,
                "skipped": skipped_count,
                "held": held_count,
                "review_required": review_required_count,
            },
            "decisions": decisions,
        }

    def list_runs_with_decisions(self) -> list[dict[str, Any]]:
        """Hydrates persisted runs and decisions from SQLite (survives app restarts)."""
        with self._connect() as conn:
            run_rows = conn.execute(
                "SELECT * FROM outreach_runs ORDER BY rowid ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in run_rows:
                dec_rows = conn.execute(
                    "SELECT * FROM outreach_decisions WHERE run_id = ? ORDER BY rowid ASC",
                    (r["run_id"],),
                ).fetchall()
                decisions = [
                    {
                        "decision_id": d["decision_id"],
                        "contact_id": d["contact_id"],
                        "full_name": d["full_name"],
                        "title": d["title"],
                        "company": d["company"],
                        "company_domain": d["company_domain"],
                        "email": d["email"],
                        "email_status": d["email_status"],
                        "decision": d["decision"],
                        "reason": d["reason"],
                        "evidence": json.loads(d["evidence_json"]),
                        "draft_subject": d["draft_subject"],
                        "draft_body": d["draft_body"],
                        "model_backend": d["model_backend"],
                    }
                    for d in dec_rows
                ]
                out.append(
                    {
                        "run_id": r["run_id"],
                        "run_label": r["run_label"],
                        "sender_teammate": r["sender_teammate"],
                        "started_at": r["started_at"],
                        "draft_only": True,
                        "live_sends_executed": int(r["live_sends_executed"]),
                        "crm_writes_executed": int(r["crm_writes_executed"]),
                        "linkedin_writes_executed": 0,
                        "summary": {
                            "total": len(decisions),
                            "drafted": int(r["drafted_count"]),
                            "skipped": int(r["skipped_count"]),
                            "held": int(r["held_count"]),
                            "review_required": int(r["review_required_count"]),
                        },
                        "decisions": decisions,
                    }
                )
        return out

    def inspect_memory_state(self) -> dict[str, Any]:
        with self._connect() as conn:
            contacts = [
                dict(r) for r in conn.execute("SELECT * FROM contacts_memory ORDER BY updated_at ASC")
            ]
            accounts = [
                dict(r) for r in conn.execute("SELECT * FROM accounts_memory ORDER BY updated_at ASC")
            ]
            runs = [
                dict(r) for r in conn.execute("SELECT * FROM outreach_runs ORDER BY started_at ASC")
            ]
            drafts = [
                dict(r)
                for r in conn.execute(
                    "SELECT decision_id, run_id, contact_id, full_name, company, company_domain, email, draft_subject, draft_body FROM outreach_decisions WHERE draft_body IS NOT NULL ORDER BY rowid ASC"
                )
            ]
        return {
            "contacts_memory": contacts,
            "accounts_memory": accounts,
            "runs": runs,
            "persisted_drafts": drafts,
        }
