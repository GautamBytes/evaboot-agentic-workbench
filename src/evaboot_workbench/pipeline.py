"""Unified end-to-end runner connecting all three parts under one observable trace."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .audience_policy import (
    POLICY_V0_NAIVE,
    POLICY_V1_GUARDED,
    POLICY_V2_OVERTIGHT,
    compare_policy_replays,
    evaluate_policy_suite,
    load_audience_fixture,
)
from .export_resume import (
    ClientInterruptedAfterAckError,
    ExportReviewManager,
    LocalEvabootProviderSimulator,
    load_export_overlap_fixture,
)
from .model_adapter import LocalModelAdapter
from .observability import TraceStore
from .outreach_memory import OutreachMemoryEngine, load_outreach_fixture


def run_complete_traced_demo(
    data_dir: str | Path,
    *,
    model: LocalModelAdapter | None = None,
    trace_store: TraceStore | None = None,
) -> dict[str, Any]:
    """Executes all 3 parts end-to-end under ONE unified trace in SQLite."""
    base = Path(data_dir)
    base.mkdir(parents=True, exist_ok=True)

    adapter = model or LocalModelAdapter()
    traces = trace_store or TraceStore(base / "traces.sqlite3")
    provider = LocalEvabootProviderSimulator(base / "provider_sim.sqlite3")
    exporter = ExportReviewManager(base / "export_jobs.sqlite3", provider)
    outreach = OutreachMemoryEngine(base / "outreach_memory.sqlite3", model=adapter)

    trace_id = traces.start_trace(
        "evaboot_sdr_complete_workflow",
        session_id="demo_session_01",
        metadata={
            "model_backend": adapter.active_backend_label,
            "mode": "local_synthetic_draft_only",
        },
    )

    # --- PART 1: Audience Policy Tests ---
    leads = load_audience_fixture()
    with traces.observe(trace_id, "part1_audience_policy_tests", obs_type="span") as p1_obs:
        r_v0 = evaluate_policy_suite(
            POLICY_V0_NAIVE, leads, model=adapter, trace_store=traces, trace_id=trace_id, parent_obs_id=p1_obs.obs_id
        )
        r_v1 = evaluate_policy_suite(
            POLICY_V1_GUARDED, leads, model=adapter, trace_store=traces, trace_id=trace_id, parent_obs_id=p1_obs.obs_id
        )
        r_v2 = evaluate_policy_suite(
            POLICY_V2_OVERTIGHT, leads, model=adapter, trace_store=traces, trace_id=trace_id, parent_obs_id=p1_obs.obs_id
        )
        diff_v0_v1 = compare_policy_replays(r_v0, r_v1)
        diff_v1_v2 = compare_policy_replays(r_v1, r_v2)
        p1_obs.output = {
            "v0_gate_passed": r_v0["release_gate"]["passed"],
            "v1_gate_passed": r_v1["release_gate"]["passed"],
            "v2_gate_passed": r_v2["release_gate"]["passed"],
            "v1_to_v2_precision": f"{r_v1['metrics']['precision']:.1%} -> {r_v2['metrics']['precision']:.1%}",
            "v2_dropped_segments": r_v2["dropped_segments"],
        }

    # --- PART 2: Export Review & Resume ---
    export_fixture = load_export_overlap_fixture()
    exporter.seed_previous_export(export_fixture["previous_export"])
    with traces.observe(trace_id, "part2_export_review_and_resume", obs_type="span") as p2_obs:
        plan = exporter.create_export_plan(
            search_name=export_fixture["proposed_search"]["search_name"],
            side_effect_list_name=export_fixture["proposed_search"]["side_effect_list_name"],
            filters=export_fixture["proposed_search"]["filters"],
            proposed_leads=export_fixture["proposed_search"]["leads"],
            trace_store=traces,
            trace_id=trace_id,
            parent_obs_id=p2_obs.obs_id,
        )
        approved = exporter.approve_plan(plan["job_id"], plan["plan_hash"])

        interrupted_error = None
        try:
            exporter.execute_or_resume_job(
                approved["job_id"],
                expected_plan_hash=approved["plan_hash"],
                simulate_client_crash_after_ack=True,
                trace_store=traces,
                trace_id=trace_id,
                parent_obs_id=p2_obs.obs_id,
            )
        except ClientInterruptedAfterAckError as exc:
            interrupted_error = str(exc)

        mid_crash_state = exporter.get_job(approved["job_id"])
        resumed_completed = exporter.execute_or_resume_job(
            approved["job_id"],
            expected_plan_hash=approved["plan_hash"],
            trace_store=traces,
            trace_id=trace_id,
            parent_obs_id=p2_obs.obs_id,
        )
        provider_ledger = provider.inspect_ledger()
        p2_obs.output = {
            "job_id": approved["job_id"],
            "interrupted_after_ack": bool(interrupted_error),
            "final_status": resumed_completed["status"],
            "provider_lists_created": provider_ledger["list_count"],
            "provider_charge_count": provider_ledger["charge_count"],
            "estimated_credits": resumed_completed["estimated_credits"],
            "recorded_charges": resumed_completed["recorded_charges"],
        }

    # --- PART 3: Memory-Backed Outreach Drafts (Run 1 -> Run 2) ---
    outreach_fixture = load_outreach_fixture()
    outreach.seed_initial_memory(outreach_fixture["initial_memory_events"])
    with traces.observe(trace_id, "part3_memory_backed_outreach_drafts", obs_type="span") as p3_obs:
        run_1 = outreach.run_outreach_batch(
            run_label="run_1_initial",
            sender_teammate=outreach_fixture["sender_teammate"],
            contacts=outreach_fixture["run_1_contacts"],
            trace_store=traces,
            trace_id=trace_id,
            parent_obs_id=p3_obs.obs_id,
        )
        run_2 = outreach.run_outreach_batch(
            run_label="run_2_memory_applied",
            sender_teammate=outreach_fixture["sender_teammate"],
            contacts=outreach_fixture["run_2_contacts"],
            trace_store=traces,
            trace_id=trace_id,
            parent_obs_id=p3_obs.obs_id,
        )
        p3_obs.output = {
            "run_1_summary": run_1["summary"],
            "run_2_summary": run_2["summary"],
            "live_sends_executed": run_1["live_sends_executed"] + run_2["live_sends_executed"],
        }

    outcome = {
        "model_backend": adapter.active_backend_label,
        "audience_v0_failed_4155": not r_v0["release_gate"]["passed"],
        "audience_v1_passed": r_v1["release_gate"]["passed"],
        "audience_v2_caught_segment_drop": "revops_gtm" in r_v2["dropped_segments"],
        "export_resumed_without_duplicate": (
            provider_ledger["list_count"] == 1 and provider_ledger["charge_count"] == 1
        ),
        "outreach_run2_decisions": {
            d["contact_id"]: d["decision"] for d in run_2["decisions"]
        },
        "live_sends_executed": 0,
    }
    traces.finish_trace(trace_id, status="OK", outcome=outcome)
    full_trace = traces.get_trace(trace_id)

    return {
        "trace_id": trace_id,
        "model_backend": adapter.active_backend_label,
        "part1_audience": {
            "v0_naive": r_v0,
            "v1_guarded": r_v1,
            "v2_overtight": r_v2,
            "diff_v0_to_v1": diff_v0_v1,
            "diff_v1_to_v2": diff_v1_v2,
        },
        "part2_export": {
            "plan": plan,
            "interrupted_error": interrupted_error,
            "mid_crash_state": mid_crash_state,
            "resumed_completed": resumed_completed,
            "provider_ledger": provider_ledger,
        },
        "part3_outreach": {
            "run_1": run_1,
            "run_2": run_2,
            "memory_state": outreach.inspect_memory_state(),
        },
        "trace": full_trace,
    }
