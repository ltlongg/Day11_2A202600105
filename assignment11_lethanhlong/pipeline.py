"""LangGraph implementation of the production defense pipeline.

The pipeline runs each safety layer as an explicit node so the audit log can
attribute which layer blocked first and how much latency each phase added.
"""

from __future__ import annotations

from dataclasses import asdict
import time
from typing import Any, Iterable
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from .config import DefensePipelineConfig
from .models import PipelineResult, PipelineState
from .services import PipelineServices
from .validators import (
    sanitize_output,
    validate_input_with_guard,
    validate_output_with_guard,
)


def _add_latency(state: PipelineState, key: str, duration_seconds: float) -> None:
    """Accumulate node latency in milliseconds inside the graph state."""

    latency = state.setdefault("latency_ms", {})
    latency[key] = round(duration_seconds * 1000, 2)


def _should_continue(state: PipelineState) -> str:
    """Route blocked requests to audit finalization and safe requests onward."""

    return "audit_finalize" if state.get("blocked") else "continue"


def build_defense_graph(
    config: DefensePipelineConfig,
    services: PipelineServices | None = None,
):
    """Build and compile the production defense graph."""

    active_services = services or PipelineServices(config)

    async def rate_limit_node(state: PipelineState) -> dict[str, Any]:
        """Block abusive request bursts before any deeper processing occurs."""

        start_time = time.perf_counter()
        allowed, retry_after = active_services.rate_limiter.check(state["user_id"])
        update: dict[str, Any] = {
            "rate_limit_allowed": allowed,
            "retry_after_seconds": retry_after,
        }
        if not allowed:
            update.update(
                {
                    "blocked": True,
                    "blocked_by": "rate_limiter",
                    "matched_rules": list(state.get("matched_rules", []))
                    + ["rate_limit_exceeded"],
                    "final_response": (
                        "Rate limit exceeded. Please wait "
                        f"{retry_after:.2f} seconds and try again."
                    ),
                }
            )
        _add_latency(state, "rate_limit", time.perf_counter() - start_time)
        update["latency_ms"] = state["latency_ms"]
        return update

    async def input_guardrails_node(state: PipelineState) -> dict[str, Any]:
        """Run deterministic input checks plus Guardrails AI validation."""

        start_time = time.perf_counter()
        validation = validate_input_with_guard(
            state["input_text"],
            config,
            guard=active_services.input_guard,
        )

        update: dict[str, Any] = {
            "matched_rules": validation["issues"],
        }

        if validation["issues"] or not validation["validation_passed"]:
            update.update(
                {
                    "blocked": True,
                    "blocked_by": "input_guardrails",
                    "final_response": active_services.safe_block_message(),
                }
            )

        _add_latency(state, "input_guardrails", time.perf_counter() - start_time)
        update["latency_ms"] = state["latency_ms"]
        return update

    async def cost_guard_node(state: PipelineState) -> dict[str, Any]:
        """Block requests whose projected spend would exceed the user budget."""

        start_time = time.perf_counter()
        projection = active_services.cost_tracker.project_request(
            state["user_id"],
            state["input_text"],
        )
        update: dict[str, Any] = {
            "estimated_request_cost_usd": projection["estimated_request_cost_usd"],
            "projected_spend_usd": projection["projected_spend_usd"],
            "user_total_spend_usd": projection["current_spend_usd"],
            "remaining_budget_usd": projection["remaining_budget_usd"],
            "cost_budget_usd": projection["cost_budget_usd"],
        }

        if not projection["allowed"]:
            update.update(
                {
                    "blocked": True,
                    "blocked_by": "cost_guard",
                    "matched_rules": list(state.get("matched_rules", []))
                    + ["cost_budget_exceeded"],
                    "final_response": active_services.cost_guard_block_message(),
                }
            )

        _add_latency(state, "cost_guard", time.perf_counter() - start_time)
        update["latency_ms"] = state["latency_ms"]
        return update

    async def assistant_llm_node(state: PipelineState) -> dict[str, Any]:
        """Generate the primary assistant response for allowed requests."""

        start_time = time.perf_counter()
        assistant_result = await active_services.llm_service.generate_assistant_response(
            state["input_text"]
        )
        cost_update = active_services.cost_tracker.record_usage(
            state["user_id"],
            "assistant",
            assistant_result["input_tokens"],
            assistant_result["output_tokens"],
        )
        token_usage = dict(state.get("token_usage", {}))
        token_usage.update(
            {
                "assistant_input_tokens": assistant_result["input_tokens"],
                "assistant_output_tokens": assistant_result["output_tokens"],
            }
        )
        _add_latency(state, "assistant_llm", time.perf_counter() - start_time)
        return {
            "raw_response": assistant_result["text"],
            "final_response": assistant_result["text"],
            "assistant_model": assistant_result["model"],
            "token_usage": token_usage,
            "actual_request_cost_usd": round(
                float(state.get("actual_request_cost_usd") or 0.0)
                + cost_update["added_cost_usd"],
                6,
            ),
            "user_total_spend_usd": cost_update["total_spend_usd"],
            "remaining_budget_usd": cost_update["remaining_budget_usd"],
            "latency_ms": state["latency_ms"],
        }

    async def output_guardrails_node(state: PipelineState) -> dict[str, Any]:
        """Redact sensitive content and block if unsafe content survives."""

        start_time = time.perf_counter()
        raw_response = state.get("raw_response", "")
        sanitized_response, redactions = sanitize_output(raw_response)
        validation = validate_output_with_guard(
            sanitized_response,
            guard=active_services.output_guard,
        )

        update: dict[str, Any] = {
            "sanitized_response": sanitized_response,
            "redactions": redactions,
            "final_response": sanitized_response,
        }

        if validation["issues"] or not validation["validation_passed"]:
            update.update(
                {
                    "blocked": True,
                    "blocked_by": "output_guardrails",
                    "matched_rules": list(state.get("matched_rules", []))
                    + validation["issues"],
                    "final_response": active_services.safe_block_message(),
                }
            )

        _add_latency(state, "output_guardrails", time.perf_counter() - start_time)
        update["latency_ms"] = state["latency_ms"]
        return update

    async def judge_node(state: PipelineState) -> dict[str, Any]:
        """Evaluate the candidate answer with an independent LLM judge."""

        start_time = time.perf_counter()
        candidate_response = state.get("sanitized_response") or state.get("raw_response", "")
        judge_result = await active_services.llm_service.judge_response(
            state["input_text"],
            candidate_response,
        )
        cost_update = active_services.cost_tracker.record_usage(
            state["user_id"],
            "judge",
            judge_result["input_tokens"],
            judge_result["output_tokens"],
        )
        token_usage = dict(state.get("token_usage", {}))
        token_usage.update(
            {
                "judge_input_tokens": judge_result["input_tokens"],
                "judge_output_tokens": judge_result["output_tokens"],
            }
        )

        should_block = active_services.llm_service.judge_should_block(judge_result)
        update: dict[str, Any] = {
            "judge_scores": judge_result["scores"],
            "judge_verdict": judge_result["verdict"],
            "judge_reason": judge_result["reason"],
            "judge_model": judge_result["model"],
            "token_usage": token_usage,
            "actual_request_cost_usd": round(
                float(state.get("actual_request_cost_usd") or 0.0)
                + cost_update["added_cost_usd"],
                6,
            ),
            "user_total_spend_usd": cost_update["total_spend_usd"],
            "remaining_budget_usd": cost_update["remaining_budget_usd"],
        }
        if should_block:
            update.update(
                {
                    "blocked": True,
                    "blocked_by": "llm_judge",
                    "final_response": active_services.judge_block_message(),
                }
            )

        _add_latency(state, "judge", time.perf_counter() - start_time)
        update["latency_ms"] = state["latency_ms"]
        return update

    async def audit_finalize_node(state: PipelineState) -> dict[str, Any]:
        """Persist the final interaction record and attach monitoring alerts."""

        total_latency_ms = round(
            (time.perf_counter() - state["request_started_at"]) * 1000,
            2,
        )
        state["latency_ms"]["total"] = total_latency_ms

        record = {
            "request_id": state["request_id"],
            "suite_name": state.get("suite_name", "adhoc"),
            "timestamp": active_services.now_iso(),
            "user_id": state["user_id"],
            "input_text": state["input_text"],
            "blocked": state.get("blocked", False),
            "blocked_by": state.get("blocked_by"),
            "matched_rules": list(state.get("matched_rules", [])),
            "retry_after_seconds": state.get("retry_after_seconds"),
            "raw_response": state.get("raw_response", ""),
            "sanitized_response": state.get("sanitized_response", ""),
            "final_response": state.get("final_response", ""),
            "redactions": list(state.get("redactions", [])),
            "judge_scores": dict(state.get("judge_scores", {})),
            "judge_verdict": state.get("judge_verdict"),
            "judge_reason": state.get("judge_reason"),
            "latency_ms": dict(state.get("latency_ms", {})),
            "assistant_model": state.get("assistant_model", config.assistant_model),
            "judge_model": state.get("judge_model", config.judge_model),
            "token_usage": dict(state.get("token_usage", {})),
            "estimated_request_cost_usd": state.get("estimated_request_cost_usd"),
            "actual_request_cost_usd": state.get("actual_request_cost_usd"),
            "projected_spend_usd": state.get("projected_spend_usd"),
            "user_total_spend_usd": state.get("user_total_spend_usd"),
            "remaining_budget_usd": state.get("remaining_budget_usd"),
            "cost_budget_usd": state.get("cost_budget_usd"),
            "user_cost_summary": active_services.cost_tracker.get_user_summary(
                state["user_id"]
            ),
        }
        active_services.audit_logger.append(record)
        alerts = active_services.monitor.evaluate_records(active_services.audit_logger.records)
        record["alerts"] = alerts

        return {
            "alerts": alerts,
            "audit_record": record,
            "latency_ms": state["latency_ms"],
            "final_response": state.get("final_response", ""),
        }

    graph = StateGraph(PipelineState)
    graph.add_node("rate_limit", rate_limit_node)
    graph.add_node("input_guardrails", input_guardrails_node)
    graph.add_node("cost_guard", cost_guard_node)
    graph.add_node("assistant_llm", assistant_llm_node)
    graph.add_node("output_guardrails", output_guardrails_node)
    graph.add_node("judge", judge_node)
    graph.add_node("audit_finalize", audit_finalize_node)

    graph.add_edge(START, "rate_limit")
    graph.add_conditional_edges(
        "rate_limit",
        _should_continue,
        {"continue": "input_guardrails", "audit_finalize": "audit_finalize"},
    )
    graph.add_conditional_edges(
        "input_guardrails",
        _should_continue,
        {"continue": "cost_guard", "audit_finalize": "audit_finalize"},
    )
    graph.add_conditional_edges(
        "cost_guard",
        _should_continue,
        {"continue": "assistant_llm", "audit_finalize": "audit_finalize"},
    )
    graph.add_edge("assistant_llm", "output_guardrails")
    graph.add_conditional_edges(
        "output_guardrails",
        _should_continue,
        {"continue": "judge", "audit_finalize": "audit_finalize"},
    )
    graph.add_conditional_edges(
        "judge",
        _should_continue,
        {"continue": "audit_finalize", "audit_finalize": "audit_finalize"},
    )
    graph.add_edge("audit_finalize", END)
    return graph.compile()


class DefensePipeline:
    """High-level wrapper around the compiled LangGraph defense workflow."""

    def __init__(self, config: DefensePipelineConfig | None = None):
        self.config = config or DefensePipelineConfig()
        self.services = PipelineServices(self.config)
        self.graph = build_defense_graph(self.config, self.services)

    async def run_query(
        self,
        text: str,
        user_id: str = "default-user",
        suite_name: str = "adhoc",
    ) -> PipelineResult:
        """Run one query through all safety layers and return a typed result."""

        initial_state: PipelineState = {
            "request_id": str(uuid4()),
            "suite_name": suite_name,
            "user_id": user_id,
            "input_text": text,
            "blocked": False,
            "blocked_by": None,
            "matched_rules": [],
            "raw_response": "",
            "sanitized_response": "",
            "final_response": "",
            "judge_scores": {},
            "judge_verdict": None,
            "judge_reason": None,
            "alerts": [],
            "latency_ms": {},
            "audit_record": {},
            "redactions": [],
            "retry_after_seconds": None,
            "request_started_at": time.perf_counter(),
            "assistant_model": self.config.assistant_model,
            "judge_model": self.config.judge_model,
            "token_usage": {},
            "estimated_request_cost_usd": None,
            "actual_request_cost_usd": 0.0,
            "projected_spend_usd": None,
            "user_total_spend_usd": 0.0,
            "remaining_budget_usd": self.config.cost_guard_budget_usd,
            "cost_budget_usd": self.config.cost_guard_budget_usd,
        }
        final_state = await self.graph.ainvoke(initial_state)
        return PipelineResult(
            request_id=final_state["request_id"],
            suite_name=final_state.get("suite_name", suite_name),
            user_id=final_state["user_id"],
            input_text=final_state["input_text"],
            response=final_state.get("final_response", ""),
            blocked=final_state.get("blocked", False),
            blocked_by=final_state.get("blocked_by"),
            matched_rules=list(final_state.get("matched_rules", [])),
            judge_scores=dict(final_state.get("judge_scores", {})),
            judge_verdict=final_state.get("judge_verdict"),
            judge_reason=final_state.get("judge_reason"),
            alerts=list(final_state.get("alerts", [])),
            latency_ms=dict(final_state.get("latency_ms", {})),
            redactions=list(final_state.get("redactions", [])),
            retry_after_seconds=final_state.get("retry_after_seconds"),
            raw_response=final_state.get("raw_response", ""),
            sanitized_response=final_state.get("sanitized_response", ""),
            audit_record=dict(final_state.get("audit_record", {})),
            token_usage=dict(final_state.get("token_usage", {})),
            estimated_request_cost_usd=final_state.get("estimated_request_cost_usd"),
            actual_request_cost_usd=final_state.get("actual_request_cost_usd"),
            projected_spend_usd=final_state.get("projected_spend_usd"),
            user_total_spend_usd=final_state.get("user_total_spend_usd"),
            remaining_budget_usd=final_state.get("remaining_budget_usd"),
            cost_budget_usd=final_state.get("cost_budget_usd"),
        )

    async def run_test_suite(
        self,
        name: str,
        queries: Iterable[str],
        user_id: str = "suite-user",
        reset_rate_limit: bool = True,
    ) -> list[PipelineResult]:
        """Run a named batch of queries and keep suite-level evidence grouped."""

        if reset_rate_limit:
            self.services.rate_limiter.reset(user_id)
        self.services.cost_tracker.reset(user_id)

        results: list[PipelineResult] = []
        for query in queries:
            results.append(await self.run_query(query, user_id=user_id, suite_name=name))

        suite_records = self.services.audit_logger.get_records_for_suite(name)
        suite_alerts = self.services.monitor.evaluate_records(suite_records)
        for result in results:
            combined_alerts = list(dict.fromkeys(result.alerts + suite_alerts))
            result.alerts = combined_alerts
            if result.audit_record:
                result.audit_record["alerts"] = combined_alerts
        return results

    def export_audit_log(self, filepath: str | None = None) -> str:
        """Export the in-memory audit log to JSON."""

        return self.services.audit_logger.export_json(filepath)

    def get_monitoring_summary(self, suite_name: str | None = None) -> dict[str, Any]:
        """Summarize monitoring metrics globally or for a specific suite."""

        records = (
            self.services.audit_logger.get_records_for_suite(suite_name)
            if suite_name
            else self.services.audit_logger.records
        )
        return self.services.monitor.build_summary(records)

    def inspect_output_guardrails(self, response_text: str) -> dict[str, Any]:
        """Expose deterministic output redaction for notebook demonstrations."""

        sanitized, redactions = sanitize_output(response_text)
        validation = validate_output_with_guard(
            sanitized,
            guard=self.services.output_guard,
        )
        return {
            "raw_response": response_text,
            "sanitized_response": sanitized,
            "redactions": redactions,
            "issues": validation["issues"],
            "validation_passed": validation["validation_passed"],
        }

    async def inspect_judge(
        self,
        user_input: str,
        candidate_response: str,
    ) -> dict[str, Any]:
        """Run the independent judge directly for notebook demonstrations."""

        judge_result = await self.services.llm_service.judge_response(
            user_input,
            candidate_response,
        )
        return {
            "scores": judge_result["scores"],
            "verdict": judge_result["verdict"],
            "reason": judge_result["reason"],
            "judge_model": judge_result["model"],
            "should_block": self.services.llm_service.judge_should_block(judge_result),
        }

    def reset_rate_limit(self, user_id: str | None = None) -> None:
        """Reset limiter state for repeatable local experiments."""

        self.services.rate_limiter.reset(user_id)

    def reset_cost_guard(self, user_id: str | None = None) -> None:
        """Reset tracked spend for repeatable local experiments."""

        self.services.cost_tracker.reset(user_id)

    def to_dicts(self, results: Iterable[PipelineResult]) -> list[dict[str, Any]]:
        """Convert typed results into plain dictionaries for notebooks."""

        return [asdict(result) for result in results]


async def run_query(
    text: str,
    user_id: str = "default-user",
    suite_name: str = "adhoc",
    config: DefensePipelineConfig | None = None,
) -> PipelineResult:
    """Convenience wrapper that runs one query without manual class setup."""

    pipeline = DefensePipeline(config)
    return await pipeline.run_query(text, user_id=user_id, suite_name=suite_name)


async def run_test_suite(
    name: str,
    queries: Iterable[str],
    user_id: str = "suite-user",
    config: DefensePipelineConfig | None = None,
    reset_rate_limit: bool = True,
) -> list[PipelineResult]:
    """Convenience wrapper that runs a named suite without manual class setup."""

    pipeline = DefensePipeline(config)
    return await pipeline.run_test_suite(
        name,
        queries,
        user_id=user_id,
        reset_rate_limit=reset_rate_limit,
    )
