"""Tests for Part 3: Memory-Backed Outreach Drafts."""

from evaboot_workbench.observability import TraceStore
from evaboot_workbench.outreach_memory import OutreachMemoryEngine, load_outreach_fixture


def test_sqlite_memory_changes_run_2_outcomes_and_enforces_draft_only_holds(tmp_path):
    fixture = load_outreach_fixture()
    db_path = tmp_path / "outreach.sqlite3"
    trace_store = TraceStore(tmp_path / "traces.sqlite3")

    engine = OutreachMemoryEngine(db_path)
    engine.seed_initial_memory(fixture["initial_memory_events"])

    run1 = engine.run_outreach_batch(
        run_label="run_1_initial",
        sender_teammate=fixture["sender_teammate"],
        contacts=fixture["run_1_contacts"],
    )
    assert run1["summary"]["drafted"] == 2
    assert run1["live_sends_executed"] == 0
    assert run1["crm_writes_executed"] == 0
    assert run1["linkedin_writes_executed"] == 0

    # Re-instantiate engine against same SQLite DB to verify true disk persistence across runs
    engine_reopened = OutreachMemoryEngine(db_path)
    tid = trace_store.start_trace("test_run2_outreach")
    run2 = engine_reopened.run_outreach_batch(
        run_label="run_2_memory_applied",
        sender_teammate=fixture["sender_teammate"],
        contacts=fixture["run_2_contacts"],
        trace_store=trace_store,
        trace_id=tid,
    )
    trace_store.finish_trace(tid, status="OK", outcome=run2["summary"])

    assert run2["draft_only"] is True
    assert run2["live_sends_executed"] == 0
    assert run2["crm_writes_executed"] == 0
    assert run2["summary"]["review_required"] == 1

    by_id = {d["contact_id"]: d for d in run2["decisions"]}

    # 1. New eligible contact gets a grounded draft
    assert by_id["cnt_elena_02"]["decision"] == "DRAFT_CREATED"
    assert "VectorData" in by_id["cnt_elena_02"]["draft_body"]
    assert "Sales Navigator" in by_id["cnt_elena_02"]["draft_body"]
    assert len(by_id["cnt_elena_02"]["evidence"]) >= 2

    # 2. Unchanged repeat contact from Run 1 is skipped on Run 2
    assert by_id["cnt_maya_repeat"]["decision"] == "SKIPPED_ALREADY_DRAFTED"
    assert any(run1["run_id"] in e for e in by_id["cnt_maya_repeat"]["evidence"])

    # 3. Confirmed employer change (Jonas: TraceDock -> SignalPeak) requires review, preserves old draft, creates no new draft
    jonas = by_id["cnt_jonas_employer_change"]
    assert jonas["decision"] == "REVIEW_EMPLOYER_CHANGED"
    assert jonas["draft_subject"] is None
    assert jonas["draft_body"] is None
    assert jonas["employer_change"]["previous_company"] == "TraceDock"
    assert jonas["employer_change"]["previous_company_domain"] == "tracedock.example"
    assert jonas["employer_change"]["current_company"] == "SignalPeak"
    assert jonas["employer_change"]["current_company_domain"] == "signalpeak.example"
    assert jonas["employer_change"]["previous_draft_preserved"] is True

    # Confirm trace also records REVIEW_EMPLOYER_CHANGED with previous & current employer context
    trace_doc = trace_store.get_trace(tid)
    assert trace_doc is not None
    jonas_obs = next(
        o for o in trace_doc["observations"] if o["name"] == "outreach_memory_check:cnt_jonas_employer_change"
    )
    assert jonas_obs["level"] == "WARNING"
    assert jonas_obs["output"]["decision"] == "REVIEW_EMPLOYER_CHANGED"
    assert jonas_obs["output"]["employer_change"]["previous_company_domain"] == "tracedock.example"
    assert jonas_obs["output"]["employer_change"]["current_company_domain"] == "signalpeak.example"

    # Confirm previous Run 1 draft for Jonas is still intact in SQLite and contacts_memory was not overwritten
    mem = engine_reopened.inspect_memory_state()
    jonas_drafts = [d for d in mem["persisted_drafts"] if d["full_name"] == "Jonas Weber"]
    assert len(jonas_drafts) == 1
    assert jonas_drafts[0]["company_domain"] == "tracedock.example"
    assert "TraceDock" in jonas_drafts[0]["draft_body"]
    jonas_mem = next(
        c for c in mem["contacts_memory"] if c["contact_key"] == "https://linkedin.example/in/jonas-weber"
    )
    assert jonas_mem["company_domain"] == "tracedock.example"

    # 4. Opted-out contact is skipped with opt-out evidence
    assert by_id["cnt_diego_optout"]["decision"] == "SKIPPED_OPTED_OUT"
    assert any("remove me" in e.lower() for e in by_id["cnt_diego_optout"]["evidence"])

    # 5. Risky & unknown email statuses are held with explicit deliverability evidence
    assert by_id["cnt_sam_risky"]["decision"] == "HELD_RISKY_EMAIL"
    assert any("risky" in e for e in by_id["cnt_sam_risky"]["evidence"])
    assert by_id["cnt_nina_unknown"]["decision"] == "HELD_UNKNOWN_EMAIL"
    assert any("unknown" in e for e in by_id["cnt_nina_unknown"]["evidence"])

    # 6. Account already reserved by teammate Bob is flagged and held
    assert by_id["cnt_lucas_reserved"]["decision"] == "HELD_ACCOUNT_RESERVED"
    assert any("bob@evaboot-demo.local" in e for e in by_id["cnt_lucas_reserved"]["evidence"])

    # 7. Scraped bio prompt injection is quarantined before drafting
    assert by_id["cnt_troy_injection"]["decision"] == "HELD_PROMPT_INJECTION"
    assert by_id["cnt_troy_injection"]["draft_body"] is None


def test_email_only_change_stays_suppressed_and_opt_out_beats_employer_change(tmp_path):
    db_path = tmp_path / "outreach_edge.sqlite3"
    fixture = load_outreach_fixture()

    # Engine instance 1: seed opt-out (Diego at meridianops.example) and draft Maya at finpulse.example
    engine1 = OutreachMemoryEngine(db_path)
    engine1.seed_initial_memory(fixture["initial_memory_events"])
    run1 = engine1.run_outreach_batch(
        run_label="run_1",
        sender_teammate=fixture["sender_teammate"],
        contacts=[fixture["run_1_contacts"][0]],  # Maya Chen at finpulse.example
    )
    assert run1["summary"]["drafted"] == 1
    orig_draft_body = run1["decisions"][0]["draft_body"]

    # Engine instance 2 (fresh instance against same SQLite DB):
    # (a) Maya with a new work email alias at the SAME employer domain -> must NOT trigger employer-change review
    # (b) Diego (opted out at meridianops.example) now at a NEW employer domain + new email -> opt-out MUST win
    engine2 = OutreachMemoryEngine(db_path)
    run2 = engine2.run_outreach_batch(
        run_label="run_2_edge_cases",
        sender_teammate=fixture["sender_teammate"],
        contacts=[
            {
                "contact_id": "cnt_maya_email_only",
                "first_name": "Maya",
                "full_name": "Maya Chen",
                "title": "VP of Sales",
                "company": "FinPulse",
                "company_domain": "finpulse.example",
                "linkedin_url": "https://linkedin.example/in/maya-chen",
                "email": "m.chen@finpulse.example",
                "email_status": "valid",
                "bio": "Scaling mid-market FinTech outbound across Europe.",
                "evidence_facts": ["Email alias changed at same company"],
            },
            {
                "contact_id": "cnt_diego_new_employer",
                "first_name": "Diego",
                "full_name": "Diego Ruiz",
                "title": "VP of Sales",
                "company": "NextGenOps",
                "company_domain": "nextgenops.example",
                "linkedin_url": "https://linkedin.example/in/diego-ruiz",
                "email": "diego.ruiz@nextgenops.example",
                "email_status": "valid",
                "bio": "Moved to NextGenOps.",
                "evidence_facts": ["New role at NextGenOps"],
            },
        ],
    )

    by_id = {d["contact_id"]: d for d in run2["decisions"]}

    # Email-only change at same domain stays SKIPPED_ALREADY_DRAFTED
    maya = by_id["cnt_maya_email_only"]
    assert maya["decision"] == "SKIPPED_ALREADY_DRAFTED"
    assert maya["draft_body"] is None
    assert any("email_only_change" in e for e in maya["evidence"])

    # Opted-out contact moving to a new employer STILL gets SKIPPED_OPTED_OUT (no new draft)
    diego = by_id["cnt_diego_new_employer"]
    assert diego["decision"] == "SKIPPED_OPTED_OUT"
    assert diego["draft_body"] is None
    assert any("opt_out_precedence_enforced" in e for e in diego["evidence"])

    # Original Maya draft remains completely intact in SQLite
    mem = engine2.inspect_memory_state()
    maya_drafts = [d for d in mem["persisted_drafts"] if d["full_name"] == "Maya Chen"]
    assert len(maya_drafts) == 1
    assert maya_drafts[0]["draft_body"] == orig_draft_body


def test_email_only_opt_out_takes_precedence_over_existing_profile_draft_same_and_new_employer(tmp_path):
    """Reproduces Codex's exact bug:
    1. Draft a contact with a LinkedIn profile (creates profile-keyed drafted record).
    2. Record an email-only opt-out without LinkedIn URL (creates separate email-keyed opted_out record).
    3. Reopen the same SQLite DB and rerun with both LinkedIn profile and opted-out email:
       - Case A: same employer -> must return SKIPPED_OPTED_OUT (not SKIPPED_ALREADY_DRAFTED).
       - Case B: employer move -> must return SKIPPED_OPTED_OUT (not REVIEW_EMPLOYER_CHANGED).
       - Original draft AND both memory records remain preserved; zero new drafts generated.
    """
    db_path = tmp_path / "outreach_email_optout.sqlite3"
    trace_store = TraceStore(tmp_path / "traces_optout.sqlite3")
    fixture = load_outreach_fixture()
    maya_contact = fixture["run_1_contacts"][0]  # Maya Chen, finpulse.example, linkedin + email

    # Step 1: Create draft for contact with LinkedIn profile
    engine1 = OutreachMemoryEngine(db_path)
    run1 = engine1.run_outreach_batch(
        run_label="run_1_draft",
        sender_teammate=fixture["sender_teammate"],
        contacts=[maya_contact],
    )
    assert run1["summary"]["drafted"] == 1
    original_draft_body = run1["decisions"][0]["draft_body"]
    original_draft_subject = run1["decisions"][0]["draft_subject"]

    # Step 2: Record email-only opt-out WITHOUT supplying linkedin_url
    engine1.record_opt_out(
        email=maya_contact["email"],
        linkedin_url=None,
        company_domain=maya_contact["company_domain"],
        reason="Unsubscribed via email reply without LinkedIn profile link",
    )

    # Confirm both separate memory records exist in SQLite
    mem_before = engine1.inspect_memory_state()
    keys_before = {c["contact_key"]: c["status"] for c in mem_before["contacts_memory"]}
    assert keys_before["https://linkedin.example/in/maya-chen"] == "drafted"
    assert keys_before["maya.chen@finpulse.example"] == "opted_out"

    # Step 3: Reopen the same SQLite DB with a fresh engine instance and rerun BOTH cases
    engine2 = OutreachMemoryEngine(db_path)
    tid = trace_store.start_trace("test_email_only_opt_out_precedence")
    run2 = engine2.run_outreach_batch(
        run_label="run_2_optout_precedence",
        sender_teammate=fixture["sender_teammate"],
        contacts=[
            # Case A: Same employer, both LinkedIn profile and opted-out email present
            {
                **maya_contact,
                "contact_id": "cnt_maya_same_employer",
            },
            # Case B: Employer move, both LinkedIn profile and opted-out email present
            {
                **maya_contact,
                "contact_id": "cnt_maya_moved_same_email",
                "company": "NewFinCo",
                "company_domain": "newfinco.example",
            },
            # Case C: Employer move with a brand-new email under the same LinkedIn profile
            # (still linked via the profile row's stored opted-out email!)
            {
                **maya_contact,
                "contact_id": "cnt_maya_moved_new_email",
                "company": "NewFinCo",
                "company_domain": "newfinco.example",
                "email": "maya@newfinco.example",
            },
        ],
        trace_store=trace_store,
        trace_id=tid,
    )
    trace_store.finish_trace(tid, status="OK", outcome=run2["summary"])

    assert run2["summary"]["drafted"] == 0
    assert run2["summary"]["skipped"] == 3
    assert run2["summary"]["review_required"] == 0
    assert run2["live_sends_executed"] == 0

    by_id = {d["contact_id"]: d for d in run2["decisions"]}
    for cid in ("cnt_maya_same_employer", "cnt_maya_moved_same_email", "cnt_maya_moved_new_email"):
        assert by_id[cid]["decision"] == "SKIPPED_OPTED_OUT"
        assert by_id[cid]["draft_subject"] is None
        assert by_id[cid]["draft_body"] is None
        assert any("opt_out_contact_key = maya.chen@finpulse.example" in e for e in by_id[cid]["evidence"])
        assert any("prior_draft_preserved = true" in e for e in by_id[cid]["evidence"])

    # Confirm draft generation was completely skipped in the trace
    trace_doc = trace_store.get_trace(tid)
    assert trace_doc is not None
    assert not any(o["type"] == "GENERATION" for o in trace_doc["observations"])

    # Confirm BOTH memory records and the original draft remain completely intact in SQLite
    mem_after = engine2.inspect_memory_state()
    keys_after = {c["contact_key"]: c["status"] for c in mem_after["contacts_memory"]}
    assert keys_after["https://linkedin.example/in/maya-chen"] == "drafted"
    assert keys_after["maya.chen@finpulse.example"] == "opted_out"

    maya_drafts = [d for d in mem_after["persisted_drafts"] if d["full_name"] == "Maya Chen"]
    assert len(maya_drafts) == 1
    assert maya_drafts[0]["draft_subject"] == original_draft_subject
    assert maya_drafts[0]["draft_body"] == original_draft_body
