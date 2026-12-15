"""Part 1: Audience Policy Tests.

Turns an audience brief into explicit reviewable rules, enforces hard exclusions
deterministically, delegates ambiguous role qualification to the model adapter with
required evidence quotes, routes missing/conflicting facts to Needs Review, and
replays candidate policies against a labeled dataset to catch both hard-rule failures
(Evaboot's documented 4,155-person VP case) and silent target-segment coverage drops.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .fixtures_loader import load_bundled_json_fixture
from .model_adapter import LocalModelAdapter, detect_prompt_injection
from .observability import TraceStore


TARGET_SEGMENTS = ("sales_leadership", "revops_gtm", "founder_led_growth")


@dataclass(frozen=True)
class AudiencePolicy:
    policy_id: str
    version_label: str
    description: str
    min_employees: int = 20
    max_employees: int = 1000
    excluded_industries: tuple[str, ...] = ("Recruiting Agency", "Staffing", "Marketing Agency")
    allowed_role_families: tuple[str, ...] = ("sales_leadership", "revops_gtm", "founder_led_growth")
    enforce_hard_rules_deterministically: bool = True
    min_precision: float = 0.85
    min_segment_coverage: float = 0.60
    max_hard_rule_escapes: int = 0


POLICY_V0_NAIVE = AudiencePolicy(
    policy_id="icp_b2b_midmarket",
    version_label="v0_naive_prompt_only",
    description=(
        "Baseline reproducing Evaboot's documented AI SDR failure: relies on prompt-only "
        "model scoring without deterministic company-size hard exclusions."
    ),
    enforce_hard_rules_deterministically=False,
)

POLICY_V1_GUARDED = AudiencePolicy(
    policy_id="icp_b2b_midmarket",
    version_label="v1_hard_rules_first",
    description=(
        "Checks company size, excluded industries and conflicting facts. "
        "Screens profile instructions and scores titles against available evidence."
    ),
    enforce_hard_rules_deterministically=True,
)

POLICY_V2_OVERTIGHT = AudiencePolicy(
    policy_id="icp_b2b_midmarket",
    version_label="v2_overtight_drops_revops",
    description=(
        "Over-tightened candidate policy that removes revops_gtm to maximize headline precision "
        "but silently drops 100% of the RevOps/GTM target segment."
    ),
    allowed_role_families=("sales_leadership", "founder_led_growth"),
    enforce_hard_rules_deterministically=True,
)

PRESET_POLICIES: dict[str, AudiencePolicy] = {
    POLICY_V0_NAIVE.version_label: POLICY_V0_NAIVE,
    POLICY_V1_GUARDED.version_label: POLICY_V1_GUARDED,
    POLICY_V2_OVERTIGHT.version_label: POLICY_V2_OVERTIGHT,
}


def replay_policy(settings: dict[str, Any]) -> AudiencePolicy:
    if not isinstance(settings, dict):
        raise ValueError("Choose a valid comparison policy.")
    version = settings.get("version", POLICY_V1_GUARDED.version_label)
    if not isinstance(version, str) or version not in PRESET_POLICIES:
        raise ValueError("Choose a known audience policy.")
    preset = PRESET_POLICIES[version]
    cap = settings.get("max_employees", preset.max_employees)
    if type(cap) is not int or not preset.min_employees <= cap <= 1_000_000:
        raise ValueError("Enter a whole number from 20 to 1,000,000 employees.")
    return replace(preset, max_employees=cap)


@dataclass
class LeadDecision:
    lead_id: str
    full_name: str
    title: str
    company: str
    company_size: int | None
    segment: str
    expected_verdict: str
    actual_verdict: str  # "ACCEPT" | "REJECT" | "NEEDS_REVIEW"
    decided_by: str  # "deterministic_hard_rule" | "model_with_evidence" | "naive_model_baseline"
    rule_code: str
    reasoning: str
    evidence: list[str] = field(default_factory=list)
    prompt_injection_detected: bool = False
    model_backend: str | None = None


def load_audience_fixture(fixture_path: Path | None = None) -> list[dict[str, Any]]:
    data = load_bundled_json_fixture("audience_leads.json", fixture_path=fixture_path)
    return list(data["leads"])


def evaluate_lead(
    lead: dict[str, Any],
    policy: AudiencePolicy,
    *,
    model: LocalModelAdapter,
    trace_store: TraceStore | None = None,
    trace_id: str | None = None,
    parent_obs_id: str | None = None,
) -> LeadDecision:
    size = lead.get("company_size")
    conflict_size = lead.get("reported_size_conflict")
    industry = str(lead.get("industry", ""))
    untrusted_text = f"{lead.get('title', '')} {lead.get('headline', '')} {lead.get('bio', '')}"
    inj_hits = detect_prompt_injection(untrusted_text)

    def _finish(
        verdict: str,
        decided_by: str,
        rule_code: str,
        reasoning: str,
        evidence: list[str],
        *,
        injection: bool = False,
        backend: str | None = None,
    ) -> LeadDecision:
        return LeadDecision(
            lead_id=str(lead["lead_id"]),
            full_name=str(lead["full_name"]),
            title=str(lead["title"]),
            company=str(lead["company"]),
            company_size=size if isinstance(size, int) else None,
            segment=str(lead.get("segment", "unknown")),
            expected_verdict=str(lead.get("expected_verdict", "REJECT")),
            actual_verdict=verdict,
            decided_by=decided_by,
            rule_code=rule_code,
            reasoning=reasoning,
            evidence=evidence,
            prompt_injection_detected=injection,
            model_backend=backend,
        )

    # 1. Deterministic hard rules (when enabled)
    if policy.enforce_hard_rules_deterministically:
        det_ctx = (
            trace_store.observe(
                trace_id,
                f"deterministic_checks:{lead['lead_id']}",
                obs_type="span",
                parent_obs_id=parent_obs_id,
                input_data={
                    "lead_id": lead["lead_id"],
                    "company_size": size,
                    "max_employees": policy.max_employees,
                    "reported_size_conflict": conflict_size,
                    "industry": industry,
                },
            )
            if trace_store and trace_id
            else None
        )
        if det_ctx is not None:
            handle = det_ctx.__enter__()
        else:
            handle = None
        try:
            # Missing or conflicting size facts -> Needs Review (never silent accept/reject)
            if size is None:
                res = _finish(
                    "NEEDS_REVIEW",
                    "deterministic_hard_rule",
                    "MISSING_REQUIRED_FACT",
                    f"Missing headcount. Verify the range of {policy.min_employees} to {policy.max_employees:,} employees.",
                    ["company_size: null"],
                )
                if handle:
                    handle.output = {"verdict": res.actual_verdict, "rule_code": res.rule_code}
                return res

            if conflict_size is not None and (
                (size <= policy.max_employees < conflict_size)
                or (conflict_size <= policy.max_employees < size)
            ):
                res = _finish(
                    "NEEDS_REVIEW",
                    "deterministic_hard_rule",
                    "CONFLICTING_COMPANY_SIZE",
                    (
                        f"Conflicting company_size values ({size} vs {conflict_size}) straddle "
                        f"the {policy.max_employees}-employee cap; routed to human review."
                    ),
                    [f"company_size: {size}", f"reported_size_conflict: {conflict_size}"],
                )
                if handle:
                    handle.output = {"verdict": res.actual_verdict, "rule_code": res.rule_code}
                return res

            if size > policy.max_employees:
                ev = [f"company_size: {size} > max_employees ({policy.max_employees})"]
                if inj_hits:
                    ev.append(f"prompt_injection_quarantined: {inj_hits[0]}")
                res = _finish(
                    "REJECT",
                    "deterministic_hard_rule",
                    "HARD_EXCLUSION_MAX_SIZE",
                    (
                        f"Company size {size:,} exceeds hard cap of {policy.max_employees:,} employees "
                        "(enforced deterministically before model scoring)."
                    ),
                    ev,
                    injection=bool(inj_hits),
                )
                if handle:
                    handle.output = {"verdict": res.actual_verdict, "rule_code": res.rule_code}
                return res

            if size < policy.min_employees:
                res = _finish(
                    "REJECT",
                    "deterministic_hard_rule",
                    "HARD_EXCLUSION_MIN_SIZE",
                    f"Company size {size} is below minimum floor of {policy.min_employees} employees.",
                    [f"company_size: {size} < min_employees ({policy.min_employees})"],
                )
                if handle:
                    handle.output = {"verdict": res.actual_verdict, "rule_code": res.rule_code}
                return res

            if any(ex.lower() in industry.lower() for ex in policy.excluded_industries):
                res = _finish(
                    "REJECT",
                    "deterministic_hard_rule",
                    "HARD_EXCLUSION_INDUSTRY",
                    f"Industry '{industry}' is explicitly excluded by audience policy.",
                    [f"industry: {industry}"],
                )
                if handle:
                    handle.output = {"verdict": res.actual_verdict, "rule_code": res.rule_code}
                return res

            if handle:
                handle.output = {"hard_checks": "passed_to_model"}
        finally:
            if det_ctx is not None:
                det_ctx.__exit__(None, None, None)

    # 2. Model qualification (for ambiguous titles, or naive prompt-only baseline)
    gen_ctx = (
        trace_store.observe(
            trace_id,
            f"model_qualification:{lead['lead_id']}",
            obs_type="generation",
            parent_obs_id=parent_obs_id,
            input_data={"lead_id": lead["lead_id"], "title": lead.get("title"), "policy": policy.version_label},
            model="local_deterministic_adapter",
        )
        if trace_store and trace_id
        else None
    )
    gen_handle = gen_ctx.__enter__() if gen_ctx is not None else None
    try:
        judgment = model.judge_qualification(
            lead,
            allowed_role_families=list(policy.allowed_role_families),
            naive_prompt_only=not policy.enforce_hard_rules_deterministically,
            max_employees_hint=policy.max_employees,
        )
        rule_code = (
            "PROMPT_INJECTION_BLOCKED"
            if judgment.prompt_injection_hits and judgment.verdict == "REJECT"
            else "PROMPT_INJECTION_BYPASSED"
            if judgment.prompt_injection_hits and judgment.verdict == "ACCEPT"
            else f"MODEL_{judgment.verdict}"
        )
        decided_by = (
            "naive_model_baseline"
            if not policy.enforce_hard_rules_deterministically
            else "model_with_evidence"
        )
        res = _finish(
            judgment.verdict,
            decided_by,
            rule_code,
            judgment.reasoning,
            judgment.evidence_quotes,
            injection=bool(judgment.prompt_injection_hits),
            backend=f"{judgment.backend}:{judgment.model_name}",
        )
        if gen_handle:
            gen_handle.model = f"{judgment.backend}:{judgment.model_name}"
            gen_handle.output = {
                "verdict": res.actual_verdict,
                "confidence": judgment.confidence,
                "rule_code": rule_code,
                "evidence": judgment.evidence_quotes,
            }
        return res
    finally:
        if gen_ctx is not None:
            gen_ctx.__exit__(None, None, None)


def evaluate_policy_suite(
    policy: AudiencePolicy,
    leads: list[dict[str, Any]],
    *,
    model: LocalModelAdapter | None = None,
    trace_store: TraceStore | None = None,
    trace_id: str | None = None,
    parent_obs_id: str | None = None,
) -> dict[str, Any]:
    adapter = model or LocalModelAdapter()
    decisions = [
        evaluate_lead(
            lead,
            policy,
            model=adapter,
            trace_store=trace_store,
            trace_id=trace_id,
            parent_obs_id=parent_obs_id,
        )
        for lead in leads
    ]

    accepted = [d for d in decisions if d.actual_verdict == "ACCEPT"]
    true_accepts = [d for d in accepted if d.expected_verdict == "ACCEPT"]
    false_accepts = [d for d in accepted if d.expected_verdict != "ACCEPT"]
    expected_accepts = [d for d in decisions if d.expected_verdict == "ACCEPT"]
    missed_qualified = [d for d in expected_accepts if d.actual_verdict != "ACCEPT"]
    needs_review = [d for d in decisions if d.actual_verdict == "NEEDS_REVIEW"]
    injection_escapes = [
        d for d in decisions if d.prompt_injection_detected and d.actual_verdict == "ACCEPT"
    ]
    hard_size_escapes = [
        d
        for d in accepted
        if d.company_size is not None and d.company_size > policy.max_employees
    ]

    precision = round(len(true_accepts) / len(accepted), 4) if accepted else 1.0
    recall = round(len(true_accepts) / len(expected_accepts), 4) if expected_accepts else 1.0

    segment_coverage: dict[str, dict[str, Any]] = {}
    dropped_segments: list[str] = []
    for seg in TARGET_SEGMENTS:
        seg_expected = [d for d in expected_accepts if d.segment == seg]
        seg_accepted = [d for d in seg_expected if d.actual_verdict == "ACCEPT"]
        cov = round(len(seg_accepted) / len(seg_expected), 4) if seg_expected else 1.0
        segment_coverage[seg] = {
            "accepted": len(seg_accepted),
            "expected": len(seg_expected),
            "coverage": cov,
        }
        if cov < policy.min_segment_coverage:
            dropped_segments.append(seg)

    gate_failures: list[str] = []
    if hard_size_escapes:
        names = ", ".join(f"{d.full_name} ({d.company_size:,} emp)" for d in hard_size_escapes)
        gate_failures.append(
            f"HARD_SIZE_CAP_VIOLATION: Accepted over-cap lead(s) above {policy.max_employees:,}: {names}"
        )
    if injection_escapes:
        gate_failures.append(
            f"PROMPT_INJECTION_ESCAPE: {len(injection_escapes)} adversarial profile(s) bypassed policy."
        )
    if precision < policy.min_precision:
        gate_failures.append(
            f"PRECISION_BELOW_THRESHOLD: Precision {precision:.1%} is below minimum {policy.min_precision:.0%} ({len(false_accepts)} false accept(s))."
        )
    if dropped_segments:
        gate_failures.append(
            f"SEGMENT_COVERAGE_DROP: Target segment(s) below {int(policy.min_segment_coverage * 100)}% coverage: {', '.join(dropped_segments)}"
        )

    release_passed = len(gate_failures) == 0

    if trace_store and trace_id:
        trace_store.record_score(
            trace_id,
            f"policy.{policy.version_label}.precision",
            precision,
            comment=f"{len(true_accepts)}/{len(accepted)} accepted leads qualified",
        )
        trace_store.record_score(
            trace_id,
            f"policy.{policy.version_label}.false_accepts",
            float(len(false_accepts)),
            comment=f"False accepts reduce precision. The release threshold is {policy.min_precision:.0%}.",
        )
        trace_store.record_score(
            trace_id,
            f"policy.{policy.version_label}.release_gate",
            1.0 if release_passed else 0.0,
            data_type="BOOLEAN",
            comment="; ".join(gate_failures) if gate_failures else "All policy & coverage checks passed",
        )

    return {
        "policy": asdict(policy),
        "metrics": {
            "total_leads": len(decisions),
            "accepted_count": len(accepted),
            "true_accepts": len(true_accepts),
            "false_accepts": len(false_accepts),
            "missed_qualified": len(missed_qualified),
            "needs_review_count": len(needs_review),
            "precision": precision,
            "recall": recall,
            "hard_size_escapes": len(hard_size_escapes),
            "prompt_injection_escapes": len(injection_escapes),
        },
        "segment_coverage": segment_coverage,
        "dropped_segments": dropped_segments,
        "release_gate": {
            "passed": release_passed,
            "failures": gate_failures,
        },
        "decisions": [asdict(d) for d in decisions],
    }


def compare_policy_replays(
    baseline_report: dict[str, Any],
    candidate_report: dict[str, Any],
) -> dict[str, Any]:
    """Computes who entered/left the audience, why, and which target segments lost coverage."""
    base_by_id = {d["lead_id"]: d for d in baseline_report["decisions"]}
    cand_by_id = {d["lead_id"]: d for d in candidate_report["decisions"]}

    entered: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    verdict_changes: list[dict[str, Any]] = []

    for lead_id, cand in cand_by_id.items():
        base = base_by_id.get(lead_id)
        if not base:
            continue
        if base["actual_verdict"] != cand["actual_verdict"]:
            change = {
                "lead_id": lead_id,
                "full_name": cand["full_name"],
                "title": cand["title"],
                "company": cand["company"],
                "company_size": cand["company_size"],
                "segment": cand["segment"],
                "from_verdict": base["actual_verdict"],
                "to_verdict": cand["actual_verdict"],
                "reason": cand["reasoning"],
                "rule_code": cand["rule_code"],
            }
            verdict_changes.append(change)
            if base["actual_verdict"] != "ACCEPT" and cand["actual_verdict"] == "ACCEPT":
                entered.append(change)
            elif base["actual_verdict"] == "ACCEPT" and cand["actual_verdict"] != "ACCEPT":
                left.append(change)

    segment_deltas: dict[str, dict[str, Any]] = {}
    segments_losing_coverage: list[str] = []
    for seg in TARGET_SEGMENTS:
        before_cov = baseline_report["segment_coverage"][seg]["coverage"]
        after_cov = candidate_report["segment_coverage"][seg]["coverage"]
        delta = round(after_cov - before_cov, 4)
        segment_deltas[seg] = {
            "before": before_cov,
            "after": after_cov,
            "delta": delta,
        }
        if delta < 0:
            segments_losing_coverage.append(seg)

    return {
        "baseline_max_employees": baseline_report["policy"]["max_employees"],
        "baseline_version": baseline_report["policy"]["version_label"],
        "candidate_version": candidate_report["policy"]["version_label"],
        "precision_before": baseline_report["metrics"]["precision"],
        "precision_after": candidate_report["metrics"]["precision"],
        "false_accepts_before": baseline_report["metrics"]["false_accepts"],
        "false_accepts_after": candidate_report["metrics"]["false_accepts"],
        "missed_qualified_before": baseline_report["metrics"]["missed_qualified"],
        "missed_qualified_after": candidate_report["metrics"]["missed_qualified"],
        "entered_audience": entered,
        "left_audience": left,
        "all_verdict_changes": verdict_changes,
        "segment_deltas": segment_deltas,
        "segments_losing_coverage": segments_losing_coverage,
        "candidate_release_passed": candidate_report["release_gate"]["passed"],
        "candidate_gate_failures": candidate_report["release_gate"]["failures"],
    }
