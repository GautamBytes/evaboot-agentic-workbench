"""Command-line entry point for Evaboot Agentic Workbench."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from .audience_policy import PRESET_POLICIES, evaluate_policy_suite, load_audience_fixture
from .model_adapter import LocalModelAdapter
from .pipeline import run_complete_traced_demo
from .web_app import create_workbench_server


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def run_eval_gate(
    *,
    policy_version: str | None = None,
    strict_suite: bool = False,
    model: LocalModelAdapter | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run Audience Policy evaluation gate suitable for CI/CD release checks."""
    adapter = model or LocalModelAdapter()
    leads = load_audience_fixture()

    if strict_suite or not policy_version:
        r_v0 = evaluate_policy_suite(PRESET_POLICIES["v0_naive_prompt_only"], leads, model=adapter)
        r_v1 = evaluate_policy_suite(PRESET_POLICIES["v1_hard_rules_first"], leads, model=adapter)
        r_v2 = evaluate_policy_suite(PRESET_POLICIES["v2_overtight_drops_revops"], leads, model=adapter)

        checks = {
            "v0_blocks_over_cap_regression": (
                not r_v0["release_gate"]["passed"] and r_v0["metrics"]["hard_size_escapes"] >= 1
            ),
            "v1_passes_release_gate": (
                r_v1["release_gate"]["passed"]
                and r_v1["metrics"]["hard_size_escapes"] == 0
                and r_v1["metrics"]["prompt_injection_escapes"] == 0
                and not r_v1["dropped_segments"]
            ),
            "v2_blocks_revops_segment_drop": (
                not r_v2["release_gate"]["passed"] and "revops_gtm" in r_v2["dropped_segments"]
            ),
        }
        all_ok = all(checks.values())
        payload = {
            "mode": "strict_suite",
            "passed": all_ok,
            "checks": checks,
            "summary": {
                "v0_hard_size_escapes": r_v0["metrics"]["hard_size_escapes"],
                "v1_precision": r_v1["metrics"]["precision"],
                "v1_segment_coverage": r_v1["segment_coverage"],
                "v2_precision": r_v2["metrics"]["precision"],
                "v2_dropped_segments": r_v2["dropped_segments"],
            },
        }
        return (0 if all_ok else 2), payload

    if policy_version not in PRESET_POLICIES:
        return 2, {
            "mode": "single_policy",
            "passed": False,
            "error": f"Unknown policy '{policy_version}'. Valid options: {sorted(PRESET_POLICIES)}",
        }

    report = evaluate_policy_suite(PRESET_POLICIES[policy_version], leads, model=adapter)
    passed = bool(report["release_gate"]["passed"])
    payload = {
        "mode": "single_policy",
        "policy": policy_version,
        "passed": passed,
        "release_gate": report["release_gate"],
        "metrics": report["metrics"],
        "dropped_segments": report["dropped_segments"],
    }
    return (0 if passed else 2), payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="evaboot-workbench",
        description=(
            "Evaboot Agentic Workbench: Audience Policy Tests, Export Review & Resume, "
            "Memory-Backed Outreach Drafts, and Local Trace Viewer."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run the complete 3-part traced demo locally and print a summary.")
    p_demo.add_argument("--data-dir", default=os.getenv("EVABOOT_DATA_DIR"), help="Directory for SQLite databases and exported trace JSON.")
    p_demo.add_argument("--ollama-model", default=os.getenv("EVABOOT_OLLAMA_MODEL"), help="Optional local Ollama model name (e.g. llama3.2).")

    p_eval = sub.add_parser(
        "eval-gate",
        help="Run the Audience Policy release gate (exits 0 on pass, 2 on policy regression).",
    )
    p_eval.add_argument(
        "--policy",
        default=None,
        choices=sorted(PRESET_POLICIES.keys()),
        help="Single policy preset to gate. Omit or pass --strict-suite to verify all 3 regression scenarios.",
    )
    p_eval.add_argument(
        "--strict-suite",
        action="store_true",
        help="Verify that v0 is blocked, v1 passes, and v2 is blocked for dropping revops_gtm.",
    )
    p_eval.add_argument("--ollama-model", default=os.getenv("EVABOOT_OLLAMA_MODEL"))

    p_serve = sub.add_parser("serve", help="Start the local interactive web workbench.")
    p_serve.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    p_serve.add_argument("--port", type=int, default=int(os.getenv("PORT", "8787")))
    p_serve.add_argument("--data-dir", default=os.getenv("EVABOOT_DATA_DIR"))
    p_serve.add_argument("--ollama-model", default=os.getenv("EVABOOT_OLLAMA_MODEL"))
    p_serve.add_argument(
        "--session-isolated",
        action="store_true",
        default=_env_flag("EVABOOT_SESSION_ISOLATED", default=False),
        help="Isolate SQLite state per browser session cookie (recommended for public hosted demos).",
    )

    args = parser.parse_args(argv)
    adapter = LocalModelAdapter(ollama_model=args.ollama_model, prefer_ollama=bool(args.ollama_model))

    if args.command == "eval-gate":
        code, payload = run_eval_gate(
            policy_version=args.policy,
            strict_suite=args.strict_suite or not args.policy,
            model=adapter,
        )
        print(json.dumps(payload, indent=2))
        return code

    if args.command == "demo":
        work_dir = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="evaboot-demo-"))
        result = run_complete_traced_demo(work_dir, model=adapter)
        trace_file = work_dir / f"trace-{result['trace_id']}.langfuse.json"
        trace_file.write_text(json.dumps(result["trace"], indent=2) + "\n", encoding="utf-8")

        p1 = result["part1_audience"]
        p2 = result["part2_export"]
        p3 = result["part3_outreach"]
        summary = {
            "data_dir": str(work_dir),
            "trace_id": result["trace_id"],
            "trace_export_path": str(trace_file),
            "model_backend": result["model_backend"],
            "part1_audience": {
                "v0_naive_gate_passed": p1["v0_naive"]["release_gate"]["passed"],
                "v0_hard_size_escapes": p1["v0_naive"]["metrics"]["hard_size_escapes"],
                "v1_guarded_gate_passed": p1["v1_guarded"]["release_gate"]["passed"],
                "v1_precision": p1["v1_guarded"]["metrics"]["precision"],
                "v2_overtight_gate_passed": p1["v2_overtight"]["release_gate"]["passed"],
                "v2_precision": p1["v2_overtight"]["metrics"]["precision"],
                "v2_dropped_segments": p1["v2_overtight"]["dropped_segments"],
            },
            "part2_export": {
                "reusable_leads": p2["plan"]["reusable_count"],
                "fresh_leads": p2["plan"]["fresh_count"],
                "estimated_credits": p2["resumed_completed"]["estimated_credits"],
                "recorded_charges": p2["resumed_completed"]["recorded_charges"],
                "provider_lists_created": p2["provider_ledger"]["list_count"],
                "provider_charge_events": p2["provider_ledger"]["charge_count"],
                "final_status": p2["resumed_completed"]["status"],
            },
            "part3_outreach": {
                "run_1_summary": p3["run_1"]["summary"],
                "run_2_summary": p3["run_2"]["summary"],
                "run_2_decisions": {d["contact_id"]: d["decision"] for d in p3["run_2"]["decisions"]},
                "live_sends_executed": 0,
            },
        }
        print(json.dumps(summary, indent=2))
        return 0

    if args.command == "serve":
        server, state = create_workbench_server(
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            model=adapter,
            session_isolated=args.session_isolated,
        )

        def _graceful_shutdown(signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _graceful_shutdown)
            except ValueError:
                pass

        print(
            f"Evaboot Agentic Workbench running at http://{args.host}:{args.port} "
            f"(model={state.model.active_backend_label}, data_dir={state.data_dir}, "
            f"session_isolated={args.session_isolated})",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
