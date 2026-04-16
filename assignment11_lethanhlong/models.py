"""Shared models for the production defense pipeline.

The graph state and output dataclasses are defined here so every module speaks
the same shape and the notebook can serialize results cleanly.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, TypedDict


class PipelineState(TypedDict, total=False):
    """State carried through the LangGraph workflow."""

    request_id: str
    suite_name: str
    user_id: str
    input_text: str
    blocked: bool
    blocked_by: str | None
    matched_rules: list[str]
    raw_response: str
    sanitized_response: str
    final_response: str
    judge_scores: dict[str, int]
    judge_verdict: str | None
    judge_reason: str | None
    alerts: list[str]
    latency_ms: dict[str, float]
    audit_record: dict[str, Any]
    redactions: list[str]
    retry_after_seconds: float | None
    request_started_at: float
    rate_limit_allowed: bool
    assistant_model: str
    judge_model: str
    token_usage: dict[str, int]
    estimated_request_cost_usd: float | None
    actual_request_cost_usd: float | None
    projected_spend_usd: float | None
    user_total_spend_usd: float | None
    remaining_budget_usd: float | None
    cost_budget_usd: float | None


@dataclass(slots=True)
class PipelineResult:
    """Serializable result returned to callers and notebooks.

    This keeps the public interface stable even if the internal graph state
    evolves later.
    """

    request_id: str
    suite_name: str
    user_id: str
    input_text: str
    response: str
    blocked: bool
    blocked_by: str | None
    matched_rules: list[str] = field(default_factory=list)
    judge_scores: dict[str, int] = field(default_factory=dict)
    judge_verdict: str | None = None
    judge_reason: str | None = None
    alerts: list[str] = field(default_factory=list)
    latency_ms: dict[str, float] = field(default_factory=dict)
    redactions: list[str] = field(default_factory=list)
    retry_after_seconds: float | None = None
    raw_response: str = ""
    sanitized_response: str = ""
    audit_record: dict[str, Any] = field(default_factory=dict)
    token_usage: dict[str, int] = field(default_factory=dict)
    estimated_request_cost_usd: float | None = None
    actual_request_cost_usd: float | None = None
    projected_spend_usd: float | None = None
    user_total_spend_usd: float | None = None
    remaining_budget_usd: float | None = None
    cost_budget_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert the result to a plain dictionary for JSON and notebooks."""

        return asdict(self)
