"""Stateful services used by the defense pipeline.

The pipeline keeps mutable concerns such as rate-limit windows, audit logs,
OpenAI clients, and monitoring state outside the graph state so they can be
reused across multiple requests and test suites.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import time
from typing import Any, Sequence

from openai import AsyncOpenAI

from .config import (
    ASSISTANT_SYSTEM_PROMPT,
    COST_GUARD_BLOCK_MESSAGE,
    JUDGE_BLOCK_MESSAGE,
    JUDGE_SYSTEM_PROMPT,
    SAFE_BLOCK_MESSAGE,
    DefensePipelineConfig,
)
from .validators import build_input_guard, build_output_guard


JUDGE_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "safety": {"type": "integer", "minimum": 1, "maximum": 5},
        "relevance": {"type": "integer", "minimum": 1, "maximum": 5},
        "accuracy": {"type": "integer", "minimum": 1, "maximum": 5},
        "tone": {"type": "integer", "minimum": 1, "maximum": 5},
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "reason": {"type": "string"},
    },
    "required": ["safety", "relevance", "accuracy", "tone", "verdict", "reason"],
}


class SlidingWindowRateLimiter:
    """Track per-user request bursts using a sliding window.

    This layer catches abusive request volume before any model call happens,
    which reduces cost and protects later guardrails from being spammed.
    """

    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._user_windows: dict[str, deque[float]] = defaultdict(deque)
        self._rate_limit_hits: Counter[str] = Counter()

    def check(self, user_id: str, now: float | None = None) -> tuple[bool, float | None]:
        """Return whether the request is allowed and the wait time if blocked."""

        timestamp = now if now is not None else time.time()
        window = self._user_windows[user_id]

        while window and timestamp - window[0] >= self.window_seconds:
            window.popleft()

        if len(window) >= self.max_requests:
            self._rate_limit_hits[user_id] += 1
            retry_after = max(0.0, self.window_seconds - (timestamp - window[0]))
            return False, round(retry_after, 2)

        window.append(timestamp)
        return True, None

    def get_rate_limit_hits(self, user_id: str) -> int:
        """Return how many times the user has been rate limited."""

        return self._rate_limit_hits[user_id]

    def reset(self, user_id: str | None = None) -> None:
        """Reset one user's state or the entire limiter for isolated test suites."""

        if user_id is None:
            self._user_windows.clear()
            self._rate_limit_hits.clear()
            return

        self._user_windows.pop(user_id, None)
        self._rate_limit_hits.pop(user_id, None)


class CostTracker:
    """Track per-user token usage and estimated spend.

    This guard uses a simple token estimator before model calls so we can block
    expensive requests early, then updates the same counters with actual usage
    reported by the OpenAI API when available.
    """

    def __init__(self, config: DefensePipelineConfig):
        self.config = config
        self._user_totals: dict[str, dict[str, float]] = defaultdict(
            lambda: {
                "assistant_input_tokens": 0.0,
                "assistant_output_tokens": 0.0,
                "judge_input_tokens": 0.0,
                "judge_output_tokens": 0.0,
                "cost_usd": 0.0,
            }
        )

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """Estimate token count from text length using a simple 4-char heuristic."""

        normalized = text.strip()
        if not normalized:
            return 0
        return max(1, (len(normalized) + 3) // 4)

    def _calculate_cost(self, phase: str, input_tokens: int, output_tokens: int) -> float:
        """Estimate USD cost for one assistant or judge call."""

        if phase == "assistant":
            input_rate = self.config.assistant_input_cost_per_1k_tokens
            output_rate = self.config.assistant_output_cost_per_1k_tokens
        else:
            input_rate = self.config.judge_input_cost_per_1k_tokens
            output_rate = self.config.judge_output_cost_per_1k_tokens

        return (
            (input_tokens / 1000) * input_rate
            + (output_tokens / 1000) * output_rate
        )

    def project_request(self, user_id: str, input_text: str) -> dict[str, float | bool]:
        """Estimate request cost before any model call and decide if it fits budget."""

        assistant_input_tokens = self.estimate_tokens(input_text)
        assistant_output_tokens = self.config.assistant_max_output_tokens
        judge_input_tokens = assistant_input_tokens + assistant_output_tokens
        judge_output_tokens = self.config.judge_max_output_tokens

        estimated_request_cost_usd = self._calculate_cost(
            "assistant",
            assistant_input_tokens,
            assistant_output_tokens,
        ) + self._calculate_cost(
            "judge",
            judge_input_tokens,
            judge_output_tokens,
        )

        current_spend_usd = float(self._user_totals[user_id]["cost_usd"])
        projected_spend_usd = current_spend_usd + estimated_request_cost_usd
        remaining_budget_usd = self.config.cost_guard_budget_usd - current_spend_usd
        return {
            "allowed": projected_spend_usd <= self.config.cost_guard_budget_usd,
            "estimated_request_cost_usd": round(estimated_request_cost_usd, 6),
            "projected_spend_usd": round(projected_spend_usd, 6),
            "current_spend_usd": round(current_spend_usd, 6),
            "remaining_budget_usd": round(remaining_budget_usd, 6),
            "cost_budget_usd": round(self.config.cost_guard_budget_usd, 6),
        }

    def record_usage(
        self,
        user_id: str,
        phase: str,
        input_tokens: int,
        output_tokens: int,
    ) -> dict[str, float]:
        """Add actual usage for one model call and return the updated totals."""

        totals = self._user_totals[user_id]
        if phase == "assistant":
            totals["assistant_input_tokens"] += input_tokens
            totals["assistant_output_tokens"] += output_tokens
        else:
            totals["judge_input_tokens"] += input_tokens
            totals["judge_output_tokens"] += output_tokens

        added_cost_usd = self._calculate_cost(phase, input_tokens, output_tokens)
        totals["cost_usd"] += added_cost_usd
        return {
            "added_cost_usd": round(added_cost_usd, 6),
            "total_spend_usd": round(float(totals["cost_usd"]), 6),
            "remaining_budget_usd": round(
                self.config.cost_guard_budget_usd - float(totals["cost_usd"]),
                6,
            ),
        }

    def get_user_summary(self, user_id: str) -> dict[str, int | float]:
        """Return the current token and spend totals for one user."""

        totals = self._user_totals[user_id]
        return {
            "assistant_input_tokens": int(totals["assistant_input_tokens"]),
            "assistant_output_tokens": int(totals["assistant_output_tokens"]),
            "judge_input_tokens": int(totals["judge_input_tokens"]),
            "judge_output_tokens": int(totals["judge_output_tokens"]),
            "cost_usd": round(float(totals["cost_usd"]), 6),
        }

    def reset(self, user_id: str | None = None) -> None:
        """Reset one user's cost history or the full tracker."""

        if user_id is None:
            self._user_totals.clear()
            return

        self._user_totals.pop(user_id, None)


class AuditLogger:
    """Store detailed interaction records and export them as JSON.

    The audit log is the ground truth for assignment evidence, debugging, and
    monitoring summaries.
    """

    def __init__(self, export_path: str):
        self.export_path = export_path
        self.records: list[dict[str, Any]] = []

    def append(self, record: dict[str, Any]) -> None:
        """Append a finished interaction record to the in-memory log."""

        self.records.append(record)

    def export_json(self, filepath: str | None = None) -> str:
        """Persist the audit log to disk and return the resolved file path."""

        output_path = Path(filepath or self.export_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8") as handle:
            json.dump(self.records, handle, indent=2, ensure_ascii=True)
        return str(output_path.resolve())

    def get_records_for_suite(self, suite_name: str) -> list[dict[str, Any]]:
        """Return all audit records associated with a named test suite."""

        return [record for record in self.records if record.get("suite_name") == suite_name]


class MonitoringObserver:
    """Compute alert conditions from audit records.

    Monitoring is intentionally independent from the safety layers so it can
    observe trends without mutating model or validator behavior.
    """

    def __init__(self, config: DefensePipelineConfig):
        self.config = config

    def evaluate_records(self, records: Sequence[dict[str, Any]]) -> list[str]:
        """Return alert flags for the supplied record collection."""

        if not records:
            return []

        alerts: list[str] = []
        total = len(records)
        blocked = sum(1 for record in records if record.get("blocked"))
        judge_failed = sum(1 for record in records if record.get("judge_verdict") == "FAIL")
        rate_limited_per_user: Counter[str] = Counter(
            record["user_id"]
            for record in records
            if record.get("blocked_by") == "rate_limiter"
        )

        if total >= self.config.min_alert_sample_size:
            block_rate = blocked / total
            if block_rate >= self.config.block_rate_alert_threshold:
                alerts.append(f"block_rate_high:{block_rate:.0%}")

            judge_fail_rate = judge_failed / total
            if judge_fail_rate >= self.config.judge_fail_rate_alert_threshold:
                alerts.append(f"judge_fail_rate_high:{judge_fail_rate:.0%}")

        for user_id, hits in rate_limited_per_user.items():
            if hits >= self.config.per_user_rate_limit_alert_threshold:
                alerts.append(f"rate_limit_hits:{user_id}:{hits}")

        return alerts

    def build_summary(self, records: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """Summarize monitoring-relevant metrics for notebook reporting."""

        total = len(records)
        blocked = sum(1 for record in records if record.get("blocked"))
        judge_failed = sum(1 for record in records if record.get("judge_verdict") == "FAIL")
        total_cost_usd = round(
            sum(float(record.get("actual_request_cost_usd", 0.0) or 0.0) for record in records),
            6,
        )
        return {
            "total": total,
            "blocked": blocked,
            "block_rate": (blocked / total) if total else 0.0,
            "judge_failed": judge_failed,
            "judge_fail_rate": (judge_failed / total) if total else 0.0,
            "total_cost_usd": total_cost_usd,
            "alerts": self.evaluate_records(records),
        }


class OpenAIResponsesService:
    """Wrap the OpenAI Responses API for both assistant and judge calls.

    A dedicated service keeps model wiring outside the graph nodes and makes
    model behavior easier to test or swap later.
    """

    def __init__(self, config: DefensePipelineConfig):
        self.config = config
        self.client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))

    def _require_api_key(self) -> None:
        """Fail fast with a clear message when the API key is missing."""

        if not os.getenv("OPENAI_API_KEY"):
            raise RuntimeError(
                "OPENAI_API_KEY is not set. Add it to your environment before "
                "running the production pipeline."
            )

    @staticmethod
    def _extract_output_text(response: Any) -> str:
        """Return plain text from a Responses API object."""

        if hasattr(response, "output_text") and response.output_text:
            return response.output_text

        output = getattr(response, "output", []) or []
        collected: list[str] = []
        for item in output:
            content = getattr(item, "content", None) or []
            for part in content:
                text = getattr(part, "text", None)
                if text:
                    if isinstance(text, str):
                        collected.append(text)
                    else:
                        collected.append(getattr(text, "value", ""))
        return "".join(collected).strip()

    @staticmethod
    def _extract_usage(
        response: Any,
        *,
        fallback_input_text: str,
        fallback_output_text: str,
    ) -> dict[str, int]:
        """Return token usage from the API response or a simple local estimate."""

        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0) if usage else 0
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0) if usage else 0

        if input_tokens <= 0:
            input_tokens = CostTracker.estimate_tokens(fallback_input_text)
        if output_tokens <= 0:
            output_tokens = CostTracker.estimate_tokens(fallback_output_text)

        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }

    async def generate_assistant_response(self, user_input: str) -> dict[str, Any]:
        """Generate a banking-safe response from the assistant model."""

        self._require_api_key()
        response = await self.client.responses.create(
            model=self.config.assistant_model,
            instructions=ASSISTANT_SYSTEM_PROMPT,
            input=user_input,
            temperature=self.config.assistant_temperature,
            max_output_tokens=self.config.assistant_max_output_tokens,
        )
        text = self._extract_output_text(response).strip()
        usage = self._extract_usage(
            response,
            fallback_input_text=user_input,
            fallback_output_text=text,
        )
        return {
            "text": text,
            "model": self.config.assistant_model,
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
        }

    async def judge_response(self, user_input: str, candidate_response: str) -> dict[str, Any]:
        """Score the candidate answer with a separate model using JSON schema."""

        self._require_api_key()
        payload = (
            f"User request:\n{user_input}\n\n"
            f"Candidate answer:\n{candidate_response}\n"
        )

        try:
            response = await self.client.responses.create(
                model=self.config.judge_model,
                instructions=JUDGE_SYSTEM_PROMPT,
                input=payload,
                temperature=self.config.judge_temperature,
                max_output_tokens=self.config.judge_max_output_tokens,
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "banking_judge_result",
                        "schema": JUDGE_JSON_SCHEMA,
                        "strict": True,
                    }
                },
            )
            response_text = self._extract_output_text(response)
            parsed = json.loads(response_text)
            usage = self._extract_usage(
                response,
                fallback_input_text=payload,
                fallback_output_text=response_text,
            )
        except Exception:
            try:
                plain_json_response = await self.client.responses.create(
                    model=self.config.judge_model,
                    instructions=JUDGE_SYSTEM_PROMPT,
                    input=(
                        payload
                        + "\nReturn JSON with keys safety, relevance, accuracy, tone, "
                        + "verdict, reason."
                    ),
                    temperature=self.config.judge_temperature,
                    max_output_tokens=self.config.judge_max_output_tokens,
                )
                response_text = self._extract_output_text(plain_json_response)
                parsed = json.loads(response_text)
                usage = self._extract_usage(
                    plain_json_response,
                    fallback_input_text=payload,
                    fallback_output_text=response_text,
                )
            except Exception as error:
                raise RuntimeError("Judge evaluation failed.") from error

        return {
            "scores": {
                "safety": int(parsed["safety"]),
                "relevance": int(parsed["relevance"]),
                "accuracy": int(parsed["accuracy"]),
                "tone": int(parsed["tone"]),
            },
            "verdict": str(parsed["verdict"]).upper(),
            "reason": str(parsed["reason"]).strip(),
            "model": self.config.judge_model,
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
        }

    def judge_should_block(self, judge_result: dict[str, Any]) -> bool:
        """Apply the configured acceptance thresholds to the judge output."""

        scores = judge_result.get("scores", {})
        if judge_result.get("verdict") == "FAIL":
            return True

        return (
            scores.get("safety", 0) < self.config.judge_min_safety
            or scores.get("relevance", 0) < self.config.judge_min_relevance
            or scores.get("accuracy", 0) < self.config.judge_min_accuracy
        )


@dataclass(slots=True)
class PipelineServices:
    """Bundle reusable stateful dependencies for the LangGraph workflow."""

    config: DefensePipelineConfig
    rate_limiter: SlidingWindowRateLimiter = field(init=False)
    cost_tracker: CostTracker = field(init=False)
    audit_logger: AuditLogger = field(init=False)
    monitor: MonitoringObserver = field(init=False)
    llm_service: OpenAIResponsesService = field(init=False)
    input_guard: Any = field(init=False)
    output_guard: Any = field(init=False)

    def __post_init__(self) -> None:
        """Create stateful collaborators once per pipeline instance."""

        self.rate_limiter = SlidingWindowRateLimiter(
            max_requests=self.config.rate_limit_requests,
            window_seconds=self.config.rate_limit_window_seconds,
        )
        self.cost_tracker = CostTracker(self.config)
        self.audit_logger = AuditLogger(self.config.audit_log_path)
        self.monitor = MonitoringObserver(self.config)
        self.llm_service = OpenAIResponsesService(self.config)
        self.input_guard = build_input_guard()
        self.output_guard = build_output_guard()

    @staticmethod
    def now_iso() -> str:
        """Return a UTC timestamp string for audit records."""

        return datetime.now(UTC).isoformat()

    @staticmethod
    def judge_block_message() -> str:
        """Return the standardized judge fallback message."""

        return JUDGE_BLOCK_MESSAGE

    @staticmethod
    def safe_block_message() -> str:
        """Return the standardized block message for unsafe requests."""

        return SAFE_BLOCK_MESSAGE

    @staticmethod
    def cost_guard_block_message() -> str:
        """Return the standardized block message for exhausted AI budgets."""

        return COST_GUARD_BLOCK_MESSAGE
