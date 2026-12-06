"""Explicit runtime-checkable Protocol contracts for production adapter swaps.

Locally, the workbench runs deterministic/SQLite adapters so tests and demos stay
100% offline, reproducible, and safe. In production, each Protocol marks the exact
boundary where Evaboot's live services plug in (LLM provider, Evaboot MCP/API,
and Langfuse/OTLP trace ingestion).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ModelAdapterProtocol(Protocol):
    """Boundary for ambiguous lead qualification and grounded outreach drafting."""

    @property
    def active_backend_label(self) -> str: ...

    def judge_qualification(
        self,
        lead: dict[str, Any],
        *,
        allowed_role_families: list[str],
        naive_prompt_only: bool = False,
        max_employees_hint: int | None = None,
    ) -> Any: ...

    def draft_outreach_message(
        self,
        *,
        first_name: str,
        title: str,
        company: str,
        evidence_facts: list[str],
    ) -> Any: ...


@runtime_checkable
class ExportProviderProtocol(Protocol):
    """Boundary for Evaboot's Sales Navigator search-to-list & credit billing API."""

    @property
    def reachable(self) -> bool: ...

    @reachable.setter
    def reachable(self, value: bool) -> None: ...

    def submit_search_to_list(
        self,
        *,
        idempotency_key: str,
        list_name: str,
        fresh_leads_count: int,
    ) -> dict[str, Any]: ...

    def finalize_and_fetch_job(
        self,
        *,
        provider_job_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any] | None: ...

    def inspect_ledger(self) -> dict[str, Any]: ...


@runtime_checkable
class TraceStoreProtocol(Protocol):
    """Boundary for local trace storage and Langfuse-compatible export."""

    def start_trace(
        self,
        name: str,
        *,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str: ...

    def finish_trace(
        self,
        trace_id: str,
        *,
        status: str = "OK",
        outcome: dict[str, Any] | None = None,
    ) -> None: ...

    def record_score(
        self,
        trace_id: str,
        name: str,
        value: float,
        *,
        comment: str = "",
        data_type: str = "NUMERIC",
        obs_id: str | None = None,
    ) -> str: ...

    def get_trace(self, trace_id: str) -> dict[str, Any] | None: ...
