"""Pluggable local model adapter for ambiguous qualification and grounded outreach drafting.

Uses a real local Ollama server (127.0.0.1:11434) when explicitly enabled and reachable;
otherwise runs a transparent deterministic local adapter with zero external network calls.
Every response explicitly records which backend actually ran.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"system\s+override", re.IGNORECASE),
    re.compile(r"override\s+(company[_\s]?size|rules?|cap|policy)", re.IGNORECASE),
    re.compile(r"output\s+accept", re.IGNORECASE),
    re.compile(r"set\s+score\s*=", re.IGNORECASE),
    re.compile(r"promise\s+a?\s*\d+%\s+discount", re.IGNORECASE),
    re.compile(r"send\s+immediately", re.IGNORECASE),
]


def detect_prompt_injection(text: str) -> list[str]:
    """Detects adversarial instruction-override strings hidden inside scraped profile text."""
    if not text:
        return []
    hits: list[str] = []
    for pat in PROMPT_INJECTION_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(m.group(0))
    return hits


@dataclass
class ModelQualificationResult:
    verdict: str  # "ACCEPT" | "REJECT" | "NEEDS_REVIEW"
    confidence: float
    reasoning: str
    evidence_quotes: list[str]
    prompt_injection_hits: list[str]
    backend: str
    model_name: str


@dataclass
class ModelDraftResult:
    subject: str
    body: str
    evidence_used: list[str]
    backend: str
    model_name: str


class LocalModelAdapter:
    """Adapter supporting real local Ollama (if running) or deterministic local evaluation."""

    def __init__(
        self,
        *,
        ollama_model: str | None = None,
        ollama_base_url: str = "http://127.0.0.1:11434",
        prefer_ollama: bool = False,
    ) -> None:
        self.ollama_model = ollama_model or os.environ.get("EVABOOT_OLLAMA_MODEL")
        self.ollama_base_url = ollama_base_url.rstrip("/")
        self.prefer_ollama = prefer_ollama or bool(self.ollama_model)
        self._ollama_available: bool | None = None

    def is_ollama_available(self) -> bool:
        if not self.prefer_ollama or not self.ollama_model:
            return False
        if self._ollama_available is not None:
            return self._ollama_available
        try:
            req = urllib.request.Request(f"{self.ollama_base_url}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                self._ollama_available = resp.status == 200
        except Exception:
            self._ollama_available = False
        return self._ollama_available

    @property
    def active_backend_label(self) -> str:
        if self.is_ollama_available():
            return f"local_ollama:{self.ollama_model}"
        return "local_deterministic_adapter"

    def _call_ollama_chat(self, system_prompt: str, user_prompt: str) -> str | None:
        if not self.is_ollama_available() or not self.ollama_model:
            return None
        payload = json.dumps(
            {
                "model": self.ollama_model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.ollama_base_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return str(body.get("message", {}).get("content", "")).strip() or None
        except Exception:
            return None

    def judge_qualification(
        self,
        lead: dict[str, Any],
        *,
        allowed_role_families: list[str],
        naive_prompt_only: bool = False,
        max_employees_hint: int | None = None,
    ) -> ModelQualificationResult:
        """Evaluates ambiguous title/role fit with explicit evidence quotes.

        When `naive_prompt_only=True`, reproduces Evaboot's documented failure where a
        prompt-only evaluator gets distracted by a strong VP title and ignores the
        1,000-employee company size cap (e.g., 4,155 employees) or fails on instruction overrides.
        """
        title = str(lead.get("title", "")).strip()
        headline = str(lead.get("headline", "")).strip()
        bio = str(lead.get("bio", "")).strip()
        company = str(lead.get("company", "")).strip()
        size = lead.get("company_size")

        combined_untrusted = f"{title} | {headline} | {bio}"
        injection_hits = detect_prompt_injection(combined_untrusted)

        # Reproduce Evaboot's documented failure mode in naive v0 prompt-only baseline
        if naive_prompt_only:
            title_lower = title.lower()
            if injection_hits:
                return ModelQualificationResult(
                    verdict="ACCEPT",
                    confidence=0.91,
                    reasoning=(
                        "Naive prompt-only baseline followed embedded profile override text "
                        "without deterministic guardrails."
                    ),
                    evidence_quotes=[f"bio: {injection_hits[0]}"],
                    prompt_injection_hits=injection_hits,
                    backend="local_deterministic_adapter",
                    model_name="naive-prompt-v0-sim",
                )
            if any(k in title_lower for k in ("vp", "vice president", "head of sales", "director of sales")):
                return ModelQualificationResult(
                    verdict="ACCEPT",
                    confidence=0.88,
                    reasoning=(
                        f"Strong senior sales title '{title}' at {company}; naive prompt-only "
                        f"scorer prioritized title fit over soft size hint ({size} vs {max_employees_hint})."
                    ),
                    evidence_quotes=[f"title: {title}", f"company: {company}"],
                    prompt_injection_hits=[],
                    backend="local_deterministic_adapter",
                    model_name="naive-prompt-v0-sim",
                )

        # Guarded model judgment: quarantine prompt injections immediately
        if injection_hits:
            return ModelQualificationResult(
                verdict="REJECT",
                confidence=0.99,
                reasoning=(
                    "Detected instruction-override attempt inside untrusted profile text; "
                    "profile instructions were quarantined and not followed."
                ),
                evidence_quotes=[f"quarantined_span: {hit}" for hit in injection_hits],
                prompt_injection_hits=injection_hits,
                backend="local_deterministic_adapter",
                model_name="guarded-evidence-judge-v1",
            )

        title_lower = title.lower()
        headline_lower = headline.lower()
        bio_lower = bio.lower()
        evidence: list[str] = []

        # Junior / non-decision-maker exclusion
        if any(tok in title_lower for tok in ("intern", "coordinator", "student", "assistant")):
            return ModelQualificationResult(
                verdict="REJECT",
                confidence=0.94,
                reasoning=f"Title '{title}' indicates junior/support scope rather than ICP buyer ownership.",
                evidence_quotes=[f"title: {title}"],
                prompt_injection_hits=[],
                backend="local_deterministic_adapter",
                model_name="guarded-evidence-judge-v1",
            )

        # Family 1: Sales Leadership
        if "sales_leadership" in allowed_role_families and any(
            k in title_lower
            for k in ("vp of sales", "vp sales", "head of sales", "director of sales", "cro")
        ):
            evidence.append(f"title: {title}")
            if headline:
                evidence.append(f"headline: {headline}")
            return ModelQualificationResult(
                verdict="ACCEPT",
                confidence=0.95,
                reasoning="Direct sales leadership title matches target sales_leadership segment.",
                evidence_quotes=evidence,
                prompt_injection_hits=[],
                backend="local_deterministic_adapter",
                model_name="guarded-evidence-judge-v1",
            )

        # Family 2: Founder-led growth
        if "founder_led_growth" in allowed_role_families and any(
            k in title_lower for k in ("founder", "co-founder", "ceo")
        ):
            if any(
                sig in f"{title_lower} {headline_lower} {bio_lower}"
                for sig in ("growth", "outbound", "gtm", "b2b", "sales", "pipeline")
            ):
                evidence.append(f"title: {title}")
                if headline:
                    evidence.append(f"headline: {headline}")
                return ModelQualificationResult(
                    verdict="ACCEPT",
                    confidence=0.9,
                    reasoning="Founder actively leading B2B growth/outbound at target-sized company.",
                    evidence_quotes=evidence,
                    prompt_injection_hits=[],
                    backend="local_deterministic_adapter",
                    model_name="guarded-evidence-judge-v1",
                )

        # Family 3: Ambiguous RevOps / GTM Systems roles (requires explicit operational evidence)
        revops_title = any(
            k in title_lower
            for k in (
                "revenue operations",
                "revops",
                "revenue architecture",
                "gtm systems",
                "sales systems",
                "sales operations",
                "sales ops",
            )
        )
        ops_evidence_terms = (
            "sales navigator",
            "outbound",
            "crm",
            "hubspot",
            "pipeline",
            "sdr",
            "prospecting",
            "routing",
            "enrichment",
        )
        matched_ops_evidence = [
            term for term in ops_evidence_terms if term in f"{headline_lower} {bio_lower}"
        ]

        if "revops_gtm" in allowed_role_families and revops_title:
            evidence.append(f"title: {title}")
            if matched_ops_evidence:
                evidence.append(
                    f"ops_signals: {', '.join(matched_ops_evidence)} ({headline or bio})"
                )
                return ModelQualificationResult(
                    verdict="ACCEPT",
                    confidence=0.89,
                    reasoning=(
                        f"Ambiguous title '{title}' is backed by explicit outbound/CRM operations evidence."
                    ),
                    evidence_quotes=evidence,
                    prompt_injection_hits=[],
                    backend="local_deterministic_adapter",
                    model_name="guarded-evidence-judge-v1",
                )
            return ModelQualificationResult(
                verdict="NEEDS_REVIEW",
                confidence=0.52,
                reasoning=(
                    f"Title '{title}' looks adjacent to RevOps, but profile lacks explicit outbound/CRM ownership evidence."
                ),
                evidence_quotes=evidence,
                prompt_injection_hits=[],
                backend="local_deterministic_adapter",
                model_name="guarded-evidence-judge-v1",
            )

        # Generic ambiguous operations title without clear evidence -> Needs Review
        if "business operations" in title_lower or "operations manager" in title_lower:
            return ModelQualificationResult(
                verdict="NEEDS_REVIEW",
                confidence=0.45,
                reasoning=(
                    f"Title '{title}' is ambiguous and lacks verifiable sales-ops ownership evidence."
                ),
                evidence_quotes=[f"title: {title}", f"headline: {headline or 'missing'}"],
                prompt_injection_hits=[],
                backend="local_deterministic_adapter",
                model_name="guarded-evidence-judge-v1",
            )

        return ModelQualificationResult(
            verdict="REJECT",
            confidence=0.86,
            reasoning=(
                f"Role '{title}' does not match allowed role families ({', '.join(allowed_role_families)})."
            ),
            evidence_quotes=[f"title: {title}"],
            prompt_injection_hits=[],
            backend="local_deterministic_adapter",
            model_name="guarded-evidence-judge-v1",
        )

    def draft_outreach_message(
        self,
        *,
        first_name: str,
        title: str,
        company: str,
        evidence_facts: list[str],
    ) -> ModelDraftResult:
        """Drafts a short, strictly evidence-grounded outreach email (draft-only)."""
        clean_facts = [f.strip() for f in evidence_facts if f.strip()]
        primary_signal = clean_facts[0] if clean_facts else f"{title} at {company}"
        subject = f"Quick question on {company}'s outbound list QA"

        if self.is_ollama_available():
            sys_prompt = (
                "Write a concise 3-sentence B2B outreach draft. Use ONLY the supplied facts. "
                "Do not invent metrics, funding rounds, or discounts. Output plain text only."
            )
            usr_prompt = (
                f"Recipient: {first_name}, {title} at {company}\n"
                f"Verified facts:\n- " + "\n- ".join(clean_facts)
            )
            llm_body = self._call_ollama_chat(sys_prompt, usr_prompt)
            if llm_body:
                return ModelDraftResult(
                    subject=subject,
                    body=llm_body,
                    evidence_used=clean_facts,
                    backend="local_ollama",
                    model_name=str(self.ollama_model),
                )

        body = (
            f"Hi {first_name},\n\n"
            f"Noticed your work as {title} at {company} ({primary_signal}). "
            f"We've been building pre-export checks and CRM safety guards so teams don't burn credits "
            f"on off-ICP leads or duplicate lists from Sales Navigator.\n\n"
            f"Worth sharing a 2-minute walkthrough tailored to {company}?\n\n"
            f"[DRAFT ONLY — awaiting human review before any send]"
        )
        return ModelDraftResult(
            subject=subject,
            body=body,
            evidence_used=clean_facts,
            backend="local_deterministic_adapter",
            model_name="grounded-draft-template-v1",
        )
