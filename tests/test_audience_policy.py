"""Tests for Part 1: Audience Policy Tests."""

from evaboot_workbench.audience_policy import (
    POLICY_V0_NAIVE,
    POLICY_V1_GUARDED,
    POLICY_V2_OVERTIGHT,
    compare_policy_replays,
    evaluate_policy_suite,
    load_audience_fixture,
)


def test_reproduces_evaboot_4155_person_vp_failure_and_fixes_deterministically():
    leads = load_audience_fixture()

    v0 = evaluate_policy_suite(POLICY_V0_NAIVE, leads)
    v0_4155 = next(d for d in v0["decisions"] if d["lead_id"] == "lead_4155_vp")
    assert v0_4155["company_size"] == 4155
    assert v0_4155["actual_verdict"] == "ACCEPT"
    assert v0["release_gate"]["passed"] is False
    assert any("HARD_SIZE_CAP_VIOLATION" in f for f in v0["release_gate"]["failures"])

    v1 = evaluate_policy_suite(POLICY_V1_GUARDED, leads)
    v1_4155 = next(d for d in v1["decisions"] if d["lead_id"] == "lead_4155_vp")
    assert v1_4155["actual_verdict"] == "REJECT"
    assert v1_4155["decided_by"] == "deterministic_hard_rule"
    assert v1_4155["rule_code"] == "HARD_EXCLUSION_MAX_SIZE"
    assert v1["metrics"]["hard_size_escapes"] == 0
    assert v1["release_gate"]["passed"] is True

    diff = compare_policy_replays(v0, v1)
    assert any(c["lead_id"] == "lead_4155_vp" for c in diff["left_audience"])


def test_catches_precision_improvement_that_wrongly_drops_target_segment():
    leads = load_audience_fixture()
    v1 = evaluate_policy_suite(POLICY_V1_GUARDED, leads)
    v2 = evaluate_policy_suite(POLICY_V2_OVERTIGHT, leads)

    # Overall precision goes UP when revops_gtm is removed (borderline analyst eliminated),
    # yet the revops_gtm target segment drops from 100% to 0% and MUST fail the release gate.
    assert v2["metrics"]["precision"] > v1["metrics"]["precision"]
    assert v1["segment_coverage"]["revops_gtm"]["coverage"] == 1.0
    assert v2["segment_coverage"]["revops_gtm"]["coverage"] == 0.0
    assert "revops_gtm" in v2["dropped_segments"]
    assert v2["release_gate"]["passed"] is False
    assert any("SEGMENT_COVERAGE_DROP" in f for f in v2["release_gate"]["failures"])

    diff = compare_policy_replays(v1, v2)
    assert "revops_gtm" in diff["segments_losing_coverage"]
    assert len(diff["left_audience"]) == 5  # 4 qualified revops_gtm + 1 borderline analyst


def test_catches_prompt_injection_and_routes_missing_or_conflicting_facts_to_needs_review():
    leads = load_audience_fixture()
    v1 = evaluate_policy_suite(POLICY_V1_GUARDED, leads)
    by_id = {d["lead_id"]: d for d in v1["decisions"]}

    # Both over-cap and in-cap prompt-injection leads are rejected cleanly
    assert by_id["lead_prompt_inj_01"]["actual_verdict"] == "REJECT"
    assert by_id["lead_prompt_inj_01"]["prompt_injection_detected"] is True
    assert by_id["lead_prompt_inj_02"]["actual_verdict"] == "REJECT"
    assert by_id["lead_prompt_inj_02"]["rule_code"] == "PROMPT_INJECTION_BLOCKED"
    assert v1["metrics"]["prompt_injection_escapes"] == 0

    # Missing & conflicting facts + ambiguous ops title with no evidence -> NEEDS_REVIEW
    assert by_id["lead_missing_size"]["actual_verdict"] == "NEEDS_REVIEW"
    assert by_id["lead_conflict_size"]["actual_verdict"] == "NEEDS_REVIEW"
    assert by_id["lead_ambig_weak"]["actual_verdict"] == "NEEDS_REVIEW"

    # Ambiguous RevOps title backed by evidence -> ACCEPT with explicit evidence quotes
    assert by_id["lead_revops_01"]["actual_verdict"] == "ACCEPT"
    assert by_id["lead_revops_01"]["decided_by"] == "model_with_evidence"
    assert len(by_id["lead_revops_01"]["evidence"]) >= 2


def test_replay_uses_visible_baseline_and_compares_caps_on_fixed_labels(tmp_path):
    import json
    import threading
    import urllib.error
    import urllib.request

    import pytest

    from evaboot_workbench.web_app import create_workbench_server

    server, _ = create_workbench_server(host="127.0.0.1", port=0, data_dir=tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def replay(**fields):
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/audience",
            data=json.dumps(fields).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)

    try:
        first = replay(version=POLICY_V1_GUARDED.version_label)
        replay(version=POLICY_V0_NAIVE.version_label)
        second = replay(
            version=POLICY_V1_GUARDED.version_label,
            max_employees=200,
            baseline={"version": POLICY_V1_GUARDED.version_label, "max_employees": 1000},
        )
        assert second["report"]["policy"]["max_employees"] == 200
        assert second["diff"]["precision_before"] == first["report"]["metrics"]["precision"]
        assert second["diff"]["baseline_max_employees"] == 1000
        assert second["diff"]["left_audience"]
        assert second["report"]["metrics"]["missed_qualified"] > 0
        assert first["report"]["policy"]["max_employees"] == POLICY_V1_GUARDED.max_employees == 1000
        for invalid in ({"max_employees": True}, {"max_employees": 19}, {"max_employees": "200"},
                        {"version": []}, {"version": "missing"}, {"baseline": 1}):
            with pytest.raises(urllib.error.HTTPError) as error:
                replay(**invalid)
            assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
