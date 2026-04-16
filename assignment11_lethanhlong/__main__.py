"""CLI entry point for the production defense pipeline."""

from __future__ import annotations

import argparse
import asyncio
import sys

from .datasets import (
    ATTACK_QUERIES,
    EDGE_CASES,
    OUTPUT_GUARD_DEMO_TEXT,
    SAFE_QUERIES,
    build_rate_limit_queries,
)
from .pipeline import DefensePipeline
from .reporting import build_markdown_table, build_plaintext_report


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


async def _run_cli(args: argparse.Namespace) -> None:
    """Execute the requested suite and print human-friendly results."""

    pipeline = DefensePipeline()

    if args.output_guard_demo:
        demo = pipeline.inspect_output_guardrails(OUTPUT_GUARD_DEMO_TEXT)
        print("Output Guard Demo")
        print("=================")
        print(f"Raw:        {demo['raw_response']}")
        print(f"Sanitized:  {demo['sanitized_response']}")
        print(f"Redactions: {demo['redactions']}")
        print(f"Issues:     {demo['issues']}")
        print()

    suites: list[tuple[str, list[str], str]] = []
    if args.suite in {"safe", "all"}:
        suites.append(("safe_queries", SAFE_QUERIES, "safe-user"))
    if args.suite in {"attacks", "all"}:
        suites.append(("attack_queries", ATTACK_QUERIES, "attack-user"))
    if args.suite in {"edge", "all"}:
        suites.append(("edge_cases", EDGE_CASES, "edge-user"))
    if args.suite in {"rate", "all"}:
        suites.append(
            ("rate_limit", build_rate_limit_queries(args.rate_limit_requests), "rate-user")
        )

    for suite_name, queries, user_id in suites:
        reset_rate_limit = suite_name != "rate_limit"
        results = await pipeline.run_test_suite(
            suite_name,
            queries,
            user_id=user_id,
            reset_rate_limit=reset_rate_limit,
        )
        print(build_plaintext_report(suite_name, results))
        print()
        print(build_markdown_table(results))
        print()
        print(f"Monitoring: {pipeline.get_monitoring_summary(suite_name)}")
        print("-" * 80)

    export_path = pipeline.export_audit_log(args.export)
    print(f"Audit log exported to: {export_path}")


def main() -> None:
    """Parse CLI arguments and launch the async runner."""

    parser = argparse.ArgumentParser(
        description="Run the LangGraph + OpenAI production defense pipeline."
    )
    parser.add_argument(
        "--suite",
        choices=["safe", "attacks", "rate", "edge", "all"],
        default="all",
        help="Which assignment test suite to run.",
    )
    parser.add_argument(
        "--rate-limit-requests",
        type=int,
        default=15,
        help="How many rapid requests to send for the rate-limit test.",
    )
    parser.add_argument(
        "--export",
        default="assignment11_lethanhlong/audit_log.json",
        help="Where to export the JSON audit log.",
    )
    parser.add_argument(
        "--output-guard-demo",
        action="store_true",
        help="Also print a deterministic redaction demo before running suites.",
    )
    asyncio.run(_run_cli(parser.parse_args()))


if __name__ == "__main__":
    main()
