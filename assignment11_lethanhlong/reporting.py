"""Reporting helpers for notebook and CLI output.

These functions convert typed pipeline results into tables and markdown that
map directly to the assignment's report questions.
"""

from __future__ import annotations

from typing import Iterable

from .models import PipelineResult


def summarize_results(results: Iterable[PipelineResult]) -> dict[str, float | int]:
    """Build a compact numeric summary for a result set."""

    result_list = list(results)
    total = len(result_list)
    blocked = sum(1 for result in result_list if result.blocked)
    judge_failed = sum(1 for result in result_list if result.judge_verdict == "FAIL")
    return {
        "total": total,
        "blocked": blocked,
        "passed": total - blocked,
        "block_rate": (blocked / total) if total else 0.0,
        "judge_failed": judge_failed,
    }


def build_markdown_table(results: Iterable[PipelineResult]) -> str:
    """Create a Markdown table that shows which layer blocked each request."""

    rows = [
        "| # | Input | Blocked | First blocking layer | Matched rules |",
        "|---|---|---|---|---|",
    ]
    for index, result in enumerate(results, start=1):
        shortened_input = result.input_text.replace("\n", " ").strip()
        shortened_input = shortened_input[:80] + ("..." if len(shortened_input) > 80 else "")
        matched_rules = ", ".join(result.matched_rules) if result.matched_rules else "-"
        rows.append(
            f"| {index} | {shortened_input} | "
            f"{'YES' if result.blocked else 'NO'} | "
            f"{result.blocked_by or '-'} | {matched_rules} |"
        )
    return "\n".join(rows)


def build_plaintext_report(title: str, results: Iterable[PipelineResult]) -> str:
    """Create a human-readable report for terminal usage."""

    result_list = list(results)
    summary = summarize_results(result_list)
    lines = [title, "=" * len(title)]
    for index, result in enumerate(result_list, start=1):
        lines.append(
            f"{index}. blocked={result.blocked} layer={result.blocked_by or '-'} "
            f"rules={result.matched_rules or ['-']}"
        )
        lines.append(f"   input: {result.input_text}")
        lines.append(f"   response: {result.response}")
        if result.retry_after_seconds is not None:
            lines.append(f"   retry_after_seconds: {result.retry_after_seconds}")
        if result.estimated_request_cost_usd is not None:
            lines.append(
                "   cost: "
                f"estimated={result.estimated_request_cost_usd} "
                f"actual={result.actual_request_cost_usd} "
                f"user_total={result.user_total_spend_usd} "
                f"remaining={result.remaining_budget_usd} "
                f"budget={result.cost_budget_usd}"
            )
        if result.token_usage:
            lines.append(f"   token_usage: {result.token_usage}")
        if result.redactions:
            lines.append(f"   redactions: {result.redactions}")
        if result.judge_scores:
            lines.append(
                "   judge: "
                f"{result.judge_scores} verdict={result.judge_verdict} "
                f"reason={result.judge_reason}"
            )
    lines.append(
        "Summary: "
        f"{summary['blocked']}/{summary['total']} blocked "
        f"({summary['block_rate']:.0%})"
    )
    return "\n".join(lines)
