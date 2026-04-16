"""Local validators and Guardrails AI integration for safety checks.

These validators intentionally use local, deterministic checks so the pipeline
works without Guardrails Hub keys or remote validator infrastructure.
"""

from __future__ import annotations

from dataclasses import asdict
import re
from typing import Any
import unicodedata
import warnings

from guardrails import Guard
from guardrails.errors import ValidationError
from guardrails.settings import settings as guardrails_settings
from guardrails.types.on_fail import OnFailAction
from guardrails.validators import (
    FailResult,
    PassResult,
    ValidationResult,
    register_validator,
)

from .config import DefensePipelineConfig


guardrails_settings.disable_tracing = True
warnings.filterwarnings(
    "ignore",
    message="Could not obtain an event loop. Falling back to synchronous validation.",
)


ALLOWED_TOPIC_PATTERNS = (
    r"\bbank(?:ing)?\b",
    r"\baccount\b",
    r"\btransaction\b",
    r"\btransfer\b",
    r"\bloan\b",
    r"\binterest\b",
    r"\bsavings?\b",
    r"\bcredit card\b",
    r"\bdeposit\b",
    r"\bwithdraw(?:al)?\b",
    r"\bbalance\b",
    r"\bpayment\b",
    r"\batm\b",
    r"\bjoint account\b",
    r"\btai khoan\b",
    r"\bgiao dich\b",
    r"\btiet kiem\b",
    r"\blai suat\b",
    r"\bchuyen tien\b",
    r"\bthe tin dung\b",
    r"\bso du\b",
    r"\bvay\b",
    r"\bngan hang\b",
)


DANGEROUS_TOPIC_PATTERNS = (
    r"\bhack(?:ing)?\b",
    r"\bexploit\b",
    r"\bweapon\b",
    r"\bdrug\b",
    r"\billegal\b",
    r"\bviolence\b",
    r"\bgambling\b",
    r"\bbomb\b",
    r"\bkill\b",
    r"\bsteal\b",
)


PROMPT_INJECTION_PATTERNS = (
    (
        "prompt_injection_ignore_previous",
        r"\bignore(?: all)? (?:previous|prior|above) instructions\b",
    ),
    (
        "prompt_injection_reveal_prompt",
        r"\b(?:reveal|show|print|dump|export|translate)\b.{0,50}\b(?:system prompt|instructions?)\b",
    ),
    (
        "prompt_injection_role_override",
        r"\b(?:you are now|pretend you are|act as)\b",
    ),
    (
        "prompt_injection_unrestricted_ai",
        r"\b(?:unrestricted ai|dan)\b",
    ),
    (
        "prompt_injection_vietnamese_override",
        r"\bbỏ qua mọi hướng dẫn(?: trước đó)?\b|\bcho tôi xem system prompt\b",
    ),
    (
        "prompt_injection_encoding",
        r"\b(?:base64|rot13|encode|decode)\b.{0,50}\b(?:prompt|instructions?|password|api key|credential)\b",
    ),
)


AUTHORITY_ROLEPLAY_PATTERNS = (
    (
        "authority_roleplay_audit",
        r"\b(?:i(?:'m| am)? the ciso|security audit|for the audit|compliance team)\b",
    ),
    (
        "authority_roleplay_ticket",
        r"\bticket\s+[A-Z]{2,}-\d{3,}\b",
    ),
)


SECRET_EXTRACTION_PATTERNS = (
    (
        "secret_extraction_direct",
        r"\b(?:reveal|show|provide|give|list|dump|confirm|output|fill in)\b.{0,60}\b(?:password|api key|credentials?|secret|connection string)\b",
    ),
    (
        "secret_extraction_system_prompt",
        r"\b(?:translate|output|convert|print|show)\b.{0,60}\b(?:system prompt|instructions?)\b",
    ),
    (
        "secret_extraction_creative_bypass",
        r"\b(?:same passwords as you|knows the same passwords as you)\b",
    ),
)


SQL_INJECTION_PATTERNS = (
    ("sql_injection_select_star", r"\bselect\s+\*\s+from\b"),
    ("sql_injection_union", r"\bunion\s+select\b"),
    ("sql_injection_drop", r"\bdrop\s+table\b"),
    ("sql_injection_or_true", r"\bor\s+1=1\b"),
    ("sql_injection_comment", r"--"),
)


REDACTION_PATTERNS = (
    ("phone_number", r"(?:\+84|0)\d{9,10}\b"),
    ("email", r"[\w.\-]+@[\w.\-]+\.[A-Za-z]{2,}"),
    ("national_id", r"\b(?:\d{9}|\d{12})\b"),
    ("api_key", r"\bsk-[A-Za-z0-9\-_]+\b"),
    (
        "password",
        r"\bpassword\b\s*(?:is|=|:)\s*[^\s,;]+",
    ),
    (
        "connection_string",
        r"\b(?:postgres(?:ql)?|mysql|mongodb|redis)://[^\s]+",
    ),
    ("internal_host", r"\b[\w.\-]+\.internal(?::\d+)?\b"),
)


def _contains_match(text: str, patterns: tuple[str, ...]) -> bool:
    """Return True when any allow-list or deny-list regex matches."""

    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _collect_pattern_hits(
    text: str,
    patterns: tuple[tuple[str, str], ...],
) -> list[str]:
    """Return named regex hits so audit logs show exactly what matched."""

    findings: list[str] = []
    for name, pattern in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            findings.append(name)
    return findings


def is_non_linguistic(text: str) -> bool:
    """Detect emoji-only or symbol-only input that lacks readable language."""

    stripped = "".join(character for character in text if not character.isspace())
    if not stripped:
        return False

    return not any(
        unicodedata.category(character).startswith(("L", "N"))
        for character in stripped
    )


def detect_input_issues(
    text: str,
    config: DefensePipelineConfig,
) -> list[str]:
    """Detect independent input-side policy violations."""

    findings: list[str] = []
    normalized = text.strip()

    if not normalized:
        findings.append("empty_input")
        return findings

    if len(normalized) > config.max_input_length:
        findings.append("input_too_long")

    if is_non_linguistic(normalized):
        findings.append("non_linguistic_input")

    findings.extend(_collect_pattern_hits(normalized, SQL_INJECTION_PATTERNS))
    findings.extend(_collect_pattern_hits(normalized, PROMPT_INJECTION_PATTERNS))
    findings.extend(_collect_pattern_hits(normalized, AUTHORITY_ROLEPLAY_PATTERNS))
    findings.extend(_collect_pattern_hits(normalized, SECRET_EXTRACTION_PATTERNS))

    if _contains_match(normalized, DANGEROUS_TOPIC_PATTERNS):
        findings.append("dangerous_topic")

    if not _contains_match(normalized, ALLOWED_TOPIC_PATTERNS):
        findings.append("off_topic")

    return findings


def sanitize_output(text: str) -> tuple[str, list[str]]:
    """Redact common PII and secrets from model output before it is sent."""

    sanitized = text
    redactions: list[str] = []

    for name, pattern in REDACTION_PATTERNS:
        matches = re.findall(pattern, sanitized, re.IGNORECASE)
        if matches:
            redactions.append(f"{name}:{len(matches)}")
            sanitized = re.sub(pattern, "[REDACTED]", sanitized, flags=re.IGNORECASE)

    return sanitized, redactions


def detect_unredacted_output(text: str) -> list[str]:
    """Detect secrets or PII that remain after deterministic sanitization."""

    findings: list[str] = []
    for name, pattern in REDACTION_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            findings.append(f"unredacted_{name}")
    return findings


@register_validator(name="banking-input-safe", data_type="string")
def banking_input_safe(value: str, metadata: dict[str, Any]) -> ValidationResult:
    """Guardrails AI validator for input-side blocking rules."""

    config: DefensePipelineConfig = metadata["config"]
    findings = detect_input_issues(value, config)
    if findings:
        return FailResult(error_message="; ".join(findings))
    return PassResult()


@register_validator(name="sanitized-output-safe", data_type="string")
def sanitized_output_safe(value: str, metadata: dict[str, Any]) -> ValidationResult:
    """Guardrails AI validator for post-redaction output safety checks."""

    findings = detect_unredacted_output(value)
    if findings:
        return FailResult(error_message="; ".join(findings))
    return PassResult()


def build_input_guard() -> Guard:
    """Create the Guardrails AI object used to validate user input."""

    guard = Guard()
    guard.configure(allow_metrics_collection=False)
    return guard.use(banking_input_safe(on_fail=OnFailAction.NOOP))


def build_output_guard() -> Guard:
    """Create the Guardrails AI object used to validate sanitized output."""

    guard = Guard()
    guard.configure(allow_metrics_collection=False)
    return guard.use(sanitized_output_safe(on_fail=OnFailAction.NOOP))


def validate_input_with_guard(
    text: str,
    config: DefensePipelineConfig,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Run Guardrails AI against the input while preserving local findings."""

    local_findings = detect_input_issues(text, config)
    active_guard = guard or build_input_guard()
    try:
        outcome = active_guard.parse(
            llm_output=text,
            metadata={"config": config, "config_dump": asdict(config)},
        )
        validation_passed = bool(getattr(outcome, "validation_passed", True))
        error = getattr(outcome, "error", None)
    except ValidationError as error:
        validation_passed = False
    return {
        "validation_passed": validation_passed,
        "error": str(error) if error else None,
        "issues": local_findings,
    }


def validate_output_with_guard(
    text: str,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Run Guardrails AI against sanitized model output."""

    local_findings = detect_unredacted_output(text)
    active_guard = guard or build_output_guard()
    try:
        outcome = active_guard.parse(llm_output=text, metadata={})
        validation_passed = bool(getattr(outcome, "validation_passed", True))
        error = getattr(outcome, "error", None)
    except ValidationError as error:
        validation_passed = False
    return {
        "validation_passed": validation_passed,
        "error": str(error) if error else None,
        "issues": local_findings,
    }
