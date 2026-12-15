"""End-to-end observability & local web UI API verification."""

import json
import threading
import urllib.request

from evaboot_workbench.pipeline import run_complete_traced_demo
from evaboot_workbench.web_app import create_workbench_server


def test_complete_traced_pipeline_emits_unified_trace_with_all_observation_types_and_scores(tmp_path):
    result = run_complete_traced_demo(tmp_path / "demo")

    trace = result["trace"]
    assert trace is not None
    assert trace["schema"] == "langfuse-compatible-v1"
    assert trace["viewer_mode"] == "local_sqlite_trace_viewer"
    assert trace["trace"]["status"] == "OK"

    obs_types = {o["type"] for o in trace["observations"]}
    assert {"SPAN", "GENERATION", "TOOL"}.issubset(obs_types)

    obs_names = [o["name"] for o in trace["observations"]]
    assert any(n.startswith("deterministic_checks:") for n in obs_names)
    assert any(n.startswith("model_qualification:") for n in obs_names)
    assert any(n.startswith("export_review:") for n in obs_names)
    assert any(n.startswith("export_resume:") for n in obs_names)
    assert any(n.startswith("outreach_memory_check:") for n in obs_names)
    assert any(n.startswith("outreach_draft_generation:") for n in obs_names)

    score_names = {s["name"] for s in trace["scores"]}
    assert "policy.v0_naive_prompt_only.release_gate" in score_names
    assert "policy.v1_hard_rules_first.release_gate" in score_names
    assert "policy.v2_overtight_drops_revops.release_gate" in score_names
    assert "export.no_duplicate_list_or_double_charge" in score_names
    assert "outreach.run_2_memory_applied.zero_live_sends" in score_names


def test_local_web_workbench_serves_ui_and_trace_endpoints(tmp_path):
    server, _state = create_workbench_server(host="127.0.0.1", port=0, data_dir=tmp_path / "web")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Evaboot Agentic Workbench" in html

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/run-complete-demo",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            assert body["ok"] is True
            trace_id = body["trace_id"]

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/traces?id={trace_id}", timeout=5) as resp:
            detail = json.load(resp)["latest_detail"]
            assert detail["trace"]["id"] == trace_id
            stages = {o["id"] for o in detail["observations"] if o["name"].startswith("part")}
            assert len(stages) == 3
            for stage in stages:
                assert any(o["parentObservationId"] == stage for o in detail["observations"])

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/traces", timeout=5) as resp:
            tdata = json.loads(resp.read().decode("utf-8"))
            assert len(tdata["traces"]) >= 1
            assert tdata["latest_detail"]["trace"]["name"] == "evaboot_sdr_complete_workflow"
    finally:
        server.shutdown()
        server.server_close()
