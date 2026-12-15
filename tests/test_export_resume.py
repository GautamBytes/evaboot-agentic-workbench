"""Tests for Part 2: Export Review & Resume."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from evaboot_workbench.export_resume import (
    ClientInterruptedAfterAckError,
    ExportReviewManager,
    LocalEvabootProviderSimulator,
    PlanApprovalError,
    load_export_overlap_fixture,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _post_json(url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _start_web_subprocess(data_dir: Path, port: int) -> subprocess.Popen:
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "evaboot_workbench",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--data-dir",
            str(data_dir),
        ],
        cwd=str(repo_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1) as resp:
                if resp.status == 200:
                    return proc
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    raise RuntimeError("Web workbench subprocess failed to become ready in time.")


def test_plan_overlap_approval_binding_and_crash_after_ack_resume_without_duplicates(tmp_path):
    fixture = load_export_overlap_fixture()
    provider = LocalEvabootProviderSimulator(tmp_path / "provider.sqlite3")
    manager = ExportReviewManager(tmp_path / "jobs.sqlite3", provider)
    manager.seed_previous_export(fixture["previous_export"])

    plan = manager.create_export_plan(
        search_name=fixture["proposed_search"]["search_name"],
        side_effect_list_name=fixture["proposed_search"]["side_effect_list_name"],
        filters=fixture["proposed_search"]["filters"],
        proposed_leads=fixture["proposed_search"]["leads"],
    )

    assert plan["reusable_count"] == 6
    assert plan["fresh_count"] == 4
    assert plan["estimated_credits"] == 4
    assert plan["independent_export_would_charge"] == 10
    assert plan["recorded_charges"] is None  # Strictly separated from estimated_credits

    # Cannot execute before approval or with wrong plan hash
    with pytest.raises(PlanApprovalError):
        manager.execute_or_resume_job(plan["job_id"])
    with pytest.raises(PlanApprovalError):
        manager.approve_plan(plan["job_id"], "wrong_hash")

    approved = manager.approve_plan(plan["job_id"], plan["plan_hash"])
    assert approved["status"] == "APPROVED"

    # Interrupt client immediately after provider accepts job
    with pytest.raises(ClientInterruptedAfterAckError):
        manager.execute_or_resume_job(
            approved["job_id"],
            expected_plan_hash=approved["plan_hash"],
            simulate_client_crash_after_ack=True,
        )

    # Reopen from SQLite with a fresh manager instance and resume
    reopened_manager = ExportReviewManager(tmp_path / "jobs.sqlite3", provider)
    mid_state = reopened_manager.get_job(approved["job_id"])
    assert mid_state is not None
    assert mid_state["status"] == "PROVIDER_ACCEPTED"
    assert mid_state["provider_job_id"] is not None

    completed = reopened_manager.execute_or_resume_job(
        approved["job_id"],
        expected_plan_hash=approved["plan_hash"],
    )
    assert completed["status"] == "COMPLETED"
    assert completed["estimated_credits"] == 4
    assert completed["recorded_charges"] == 4

    # Provider ledger proves ZERO duplicate lists and ZERO double charges
    ledger = provider.inspect_ledger()
    assert ledger["list_count"] == 1
    assert ledger["job_count"] == 1
    assert ledger["charge_count"] == 1
    assert ledger["total_recorded_charges"] == 4


def test_ambiguous_provider_outcome_enters_needs_reconciliation_and_reconciles_safely(tmp_path):
    fixture = load_export_overlap_fixture()
    provider = LocalEvabootProviderSimulator(tmp_path / "provider.sqlite3")
    manager = ExportReviewManager(tmp_path / "jobs.sqlite3", provider)
    manager.seed_previous_export(fixture["previous_export"])

    plan = manager.create_export_plan(
        search_name=fixture["proposed_search"]["search_name"],
        side_effect_list_name=fixture["proposed_search"]["side_effect_list_name"],
        filters=fixture["proposed_search"]["filters"],
        proposed_leads=fixture["proposed_search"]["leads"],
    )
    manager.approve_plan(plan["job_id"], plan["plan_hash"])

    unconfirmed = manager.execute_or_resume_job(
        plan["job_id"],
        expected_plan_hash=plan["plan_hash"],
        simulate_ambiguous_network_drop=True,
    )
    assert unconfirmed["status"] == "NEEDS_RECONCILIATION"
    assert unconfirmed["recorded_charges"] is None
    assert "Reconcile" in unconfirmed["reconciliation_note"]

    # Retrying while provider is still unreachable stays in NEEDS_RECONCILIATION without duplicating
    still_held = manager.execute_or_resume_job(plan["job_id"])
    assert still_held["status"] == "NEEDS_RECONCILIATION"

    # Once provider is reachable again, reconciliation attaches by idempotency_key with 1 list & 1 charge
    provider.reachable = True
    resolved = manager.execute_or_resume_job(plan["job_id"])
    assert resolved["status"] == "COMPLETED"
    assert resolved["recorded_charges"] == 4
    ledger = provider.inspect_ledger()
    assert ledger["list_count"] == 1
    assert ledger["charge_count"] == 1


def test_web_app_recovers_interrupted_export_across_real_process_restart_without_duplicates(tmp_path):
    data_dir = tmp_path / "restart_data"
    port1 = _find_free_port()
    proc1 = _start_web_subprocess(data_dir, port1)
    try:
        base1 = f"http://127.0.0.1:{port1}"
        planned = _post_json(f"{base1}/api/export", {"action": "plan"})
        job_id = planned["job"]["job_id"]
        plan_hash = planned["job"]["plan_hash"]
        idempotency_key = planned["job"]["idempotency_key"]

        binding = _binding(planned["job"])
        approved = _post_json(f"{base1}/api/export", {"action": "approve", **binding})
        assert approved["job"]["status"] == "APPROVED"
        assert approved["job"]["approved_plan_hash"] == plan_hash

        interrupted = _post_json(f"{base1}/api/export", {"action": "crash_after_ack", **binding})
        assert interrupted["job"]["job_id"] == job_id
        assert interrupted["job"]["status"] == "PROVIDER_ACCEPTED"
        assert interrupted["provider_ledger"]["list_count"] == 1
        assert interrupted["provider_ledger"]["charge_count"] == 1
        assert interrupted["provider_ledger"]["total_recorded_charges"] == 4
    finally:
        proc1.terminate()
        proc1.wait(timeout=5)

    # Start a completely fresh web app process against the EXACT SAME data directory
    port2 = _find_free_port()
    proc2 = _start_web_subprocess(data_dir, port2)
    try:
        base2 = f"http://127.0.0.1:{port2}"
        reopened = _post_json(f"{base2}/api/export", {"action": "status"})
        assert reopened["job"] is not None
        assert reopened["job"]["job_id"] == job_id
        assert reopened["job"]["status"] == "PROVIDER_ACCEPTED"
        assert reopened["job"]["approved_plan_hash"] == plan_hash
        assert reopened["job"]["idempotency_key"] == idempotency_key

        # Resume directly without creating or approving a new plan
        resumed = _post_json(f"{base2}/api/export", {"action": "resume", **binding})
        assert resumed["job"]["job_id"] == job_id
        assert resumed["job"]["status"] == "COMPLETED"
        assert resumed["job"]["recorded_charges"] == 4
        assert resumed["provider_ledger"]["list_count"] == 1
        assert resumed["provider_ledger"]["charge_count"] == 1
        assert resumed["provider_ledger"]["total_recorded_charges"] == 4

        # Second Resume leaves provider at exactly 1 list, 1 charge event, and 4 credits
        resumed_again = _post_json(f"{base2}/api/export", {"action": "resume", **binding})
        assert resumed_again["job"]["status"] == "COMPLETED"
        assert resumed_again["provider_ledger"]["list_count"] == 1
        assert resumed_again["provider_ledger"]["charge_count"] == 1
        assert resumed_again["provider_ledger"]["total_recorded_charges"] == 4
    finally:
        proc2.terminate()
        proc2.wait(timeout=5)


def test_web_app_preserves_needs_reconciliation_across_real_process_restart(tmp_path):
    data_dir = tmp_path / "reconcile_restart_data"
    port1 = _find_free_port()
    proc1 = _start_web_subprocess(data_dir, port1)
    try:
        base1 = f"http://127.0.0.1:{port1}"
        binding = _binding(_post_json(f"{base1}/api/export", {"action": "plan"})["job"])
        _post_json(f"{base1}/api/export", {"action": "approve", **binding})
        amb = _post_json(f"{base1}/api/export", {"action": "ambiguous", **binding})
        job_id = amb["job"]["job_id"]
        assert amb["job"]["status"] == "NEEDS_RECONCILIATION"
    finally:
        proc1.terminate()
        proc1.wait(timeout=5)

    port2 = _find_free_port()
    proc2 = _start_web_subprocess(data_dir, port2)
    try:
        base2 = f"http://127.0.0.1:{port2}"
        # Status and Resume before provider recovers keep job in NEEDS_RECONCILIATION
        status = _post_json(f"{base2}/api/export", {"action": "status"})
        assert status["job"]["job_id"] == job_id
        assert status["job"]["status"] == "NEEDS_RECONCILIATION"

        still_held = _post_json(f"{base2}/api/export", {"action": "resume", **binding})
        assert still_held["job"]["status"] == "NEEDS_RECONCILIATION"

        # Reconcile restores provider reachability and finishes with 1 list & 1 charge
        resolved = _post_json(f"{base2}/api/export", {"action": "reconcile", **binding})
        assert resolved["job"]["job_id"] == job_id
        assert resolved["job"]["status"] == "COMPLETED"
        assert resolved["provider_ledger"]["list_count"] == 1
        assert resolved["provider_ledger"]["charge_count"] == 1
        assert resolved["provider_ledger"]["total_recorded_charges"] == 4
    finally:
        proc2.terminate()
        proc2.wait(timeout=5)


@pytest.fixture
def export_api(tmp_path):
    port = _find_free_port()
    proc = _start_web_subprocess(tmp_path, port)
    try:
        def post(action, **fields):
            return _post_json(f"http://127.0.0.1:{port}/api/export", {"action": action, **fields})
        yield post
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def _binding(job):
    return {"job_id": job["job_id"], "plan_hash": job["plan_hash"]}


def test_approval_must_match_reviewed_job_even_when_plans_have_identical_contents(export_api):
    old = _binding(export_api("plan")["job"])
    current = _binding(export_api("plan")["job"])
    assert old["job_id"] != current["job_id"]
    assert old["plan_hash"] == current["plan_hash"]
    for invalid in (old, {}, {**current, "plan_hash": "wrong"}):
        with pytest.raises(urllib.error.HTTPError) as error:
            export_api("approve", **invalid)
        assert error.value.code == 409
    assert export_api("status")["job"]["status"] == "DRAFT_PLAN"
    assert export_api("approve", **current)["job"]["status"] == "APPROVED"


def test_repeat_plan_keeps_history_and_reuses_all_leads_without_another_provider_call(export_api):
    reviewed = _binding(export_api("plan")["job"])
    export_api("approve", **reviewed)
    completed = export_api("resume", **reviewed)
    again = export_api("plan")
    assert len(again["jobs"]) == 2
    assert again["job"]["estimated_credits"] == 0
    assert again["job"]["reusable_count"] == 10
    binding = _binding(again["job"])
    export_api("approve", **binding)
    reused = export_api("resume", **binding)
    assert reused["job"]["recorded_charges"] == 0
    assert reused["job"]["status"] == "COMPLETED"
    assert reused["provider_ledger"] == completed["provider_ledger"]


@pytest.mark.parametrize("action", ["ambiguous", "crash_after_ack"])
def test_new_plan_cannot_abandon_an_unsettled_export(export_api, action):
    binding = _binding(export_api("plan")["job"])
    export_api("approve", **binding)
    interrupted = export_api(action, **binding)
    with pytest.raises(urllib.error.HTTPError) as error:
        export_api("plan")
    assert error.value.code == 409
    assert export_api("status")["job"] == interrupted["job"]
    assert export_api("status")["provider_ledger"] == interrupted["provider_ledger"]


def test_explicit_demo_reset_requires_completion_and_matching_job(export_api):
    binding = _binding(export_api("plan")["job"])
    with pytest.raises(urllib.error.HTTPError) as error:
        export_api("reset", **binding)
    assert error.value.code == 409
    export_api("approve", **binding)
    export_api("resume", **binding)
    with pytest.raises(urllib.error.HTTPError) as error:
        export_api("reset", **{**binding, "job_id":"old"})
    assert error.value.code == 409
    cleared = export_api("reset", **binding)
    assert cleared["job"] is None
    assert cleared["jobs"] == []
    assert cleared["provider_ledger"]["charge_count"] == 0
    assert export_api("plan")["job"]["estimated_credits"] == 4


def test_export_score_counts_only_side_effects_of_current_job(tmp_path):
    from evaboot_workbench.observability import TraceStore

    search = load_export_overlap_fixture()["proposed_search"]
    provider = LocalEvabootProviderSimulator(tmp_path / "provider.sqlite3")
    manager = ExportReviewManager(tmp_path / "jobs.sqlite3", provider)
    traces = TraceStore(tmp_path / "traces.sqlite3")
    for size in (2, 3):
        trace = traces.start_trace("partial_overlap")
        job = manager.create_export_plan(
            search_name=search["search_name"],
            side_effect_list_name=search["side_effect_list_name"],
            filters=search["filters"],
            proposed_leads=search["leads"][:size],
        )
        manager.approve_plan(job["job_id"], job["plan_hash"])
        manager.execute_or_resume_job(job["job_id"], trace_store=traces, trace_id=trace)
        traces.finish_trace(trace, status="OK")
        assert traces.get_trace(trace)["scores"][0]["value"] == 1
    assert provider.inspect_ledger()["total_recorded_charges"] == 3
