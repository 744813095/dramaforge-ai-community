"""Deterministic content/transport retry decisions for production quality checks.

The policy deliberately consumes only structured finding fields.  In particular,
an arbitrary ``blocks_publish`` flag is a quality gate and is not evidence that a
provider or media transport failed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple


class RetryAction(str, Enum):
    ACCEPT = "accept"
    REPAIR_PROMPT = "repair_prompt"
    SWITCH_PREMIUM = "switch_premium"
    RETRY_TRANSPORT = "retry_transport"
    REVIEW = "review"


@dataclass(frozen=True)
class RetryDecision:
    """One retry decision and the counters to use for its next invocation."""

    action: RetryAction
    reason: str
    next_content_attempt: int
    next_transport_attempt: int
    excluded_config_ids: Tuple[int, ...] = ()


@dataclass(frozen=True)
class _Finding:
    code: str
    category: str
    severity: str
    blocks_publish: bool


_TRANSPORT_CODES = {
    "provider.timeout",
    "provider_timeout",
    "provider.timed_out",
    "provider_unavailable",
    "provider.unavailable",
    "provider.error",
    "provider_error",
    "provider.failed",
    "provider_failure",
    "provider.network",
    "provider_network",
    "provider.connection",
    "provider_connection",
    "provider.rate_limit",
    "provider_rate_limit",
    "provider.config",
    "provider_config",
    "generation_timeout",
    "generation.timeout",
    "generation.timed_out",
    "media.invalid",
    "media_invalid",
    "transport",
    "transport_error",
    "transport_failure",
}
_TRANSPORT_CATEGORIES = {
    "transport",
    "transport_error",
    "media",
    "media_error",
}
_TASK5_TRANSPORT_CODES = {
    "http_error",
    "media_missing",
    "unsupported_media",
    "invalid_envelope",
    "invalid_json",
    "invalid_payload",
    "route_error",
    "route_mismatch",
    "provider_config",
}
_TASK5_INVALID_CODES = {"invalid_request"}
_BUDGET_CODES = {
    "budget_exhausted",
    "budget.exhausted",
    "budget_exceeded",
    "budget.exceeded",
}
_FACT_CODES = {
    "fact_conflict",
    "fact.conflict",
    "facts_conflict",
    "facts.conflict",
    "conflict.fact",
    "conflict_fact",
}
_AMBIGUOUS_CODES = {
    "ambiguous_candidate",
    "ambiguous_candidates",
    "ambiguous.candidate",
    "ambiguous.candidates",
    "candidate.ambiguous",
    "candidate_ambiguous",
}
_PUBLISH_GATE_CODES = {
    "publish_gate_failed",
    "publish.gate.failed",
}
_QUALITY_CODES = {
    "quality_below_threshold",
    "quality.below_threshold",
}
_FINDING_SEVERITIES = {"info", "warning", "blocking"}
_MISSING = object()


def _token(value: Any) -> str:
    """Return a case-insensitive stable token, without exposing raw values."""

    value = getattr(value, "value", value)
    if not isinstance(value, str):
        return ""
    return value.strip().casefold().replace("-", "_").replace(" ", "_")


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value[name] if name in value else _MISSING
    return getattr(value, name, _MISSING)


def _normalise_findings(findings: Optional[Sequence[Any]]) -> List[_Finding]:
    if findings is None:
        return []
    if isinstance(findings, (str, bytes)) or not isinstance(
        findings, (list, tuple, set, frozenset)
    ):
        raise ValueError("findings must be a list, tuple, or set")

    result: List[_Finding] = []
    for finding in findings:
        if isinstance(finding, (str, bytes, int, float, bool)):
            raise ValueError("each finding must expose structured fields")
        if finding is None:
            raise ValueError("each finding must expose structured fields")

        raw_code = _field(finding, "code")
        raw_category = _field(finding, "category")
        raw_severity = _field(finding, "severity")
        raw_blocks_publish = _field(finding, "blocks_publish")

        for name, raw_value in (
            ("code", raw_code),
            ("category", raw_category),
        ):
            if raw_value is not _MISSING and (
                not isinstance(raw_value, str) or not raw_value.strip()
            ):
                raise ValueError(f"finding {name} must be a non-empty string")
        if raw_code is _MISSING and raw_category is _MISSING:
            raise ValueError("finding must include code or category")
        if raw_severity is not _MISSING and (
            not isinstance(raw_severity, str) or not raw_severity.strip()
        ):
            raise ValueError("finding severity must be a non-empty string")
        severity = _token(raw_severity) if raw_severity is not _MISSING else ""
        if severity and severity not in _FINDING_SEVERITIES:
            raise ValueError("finding severity must be info, warning, or blocking")
        if raw_blocks_publish is not _MISSING and not isinstance(
            raw_blocks_publish, bool
        ):
            raise ValueError("finding blocks_publish must be a boolean")

        result.append(
            _Finding(
                code=_token(raw_code) if raw_code is not _MISSING else "",
                category=_token(raw_category)
                if raw_category is not _MISSING
                else "",
                severity=severity,
                blocks_publish=raw_blocks_publish
                if raw_blocks_publish is not _MISSING
                else False,
            )
        )
    return result


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _normalise_ids(
    failed_provider_ids: Optional[Iterable[Any]],
    failed_config_ids: Optional[Iterable[Any]],
) -> Tuple[int, ...]:
    values: List[Any] = []
    for name, supplied in (
        ("failed_provider_ids", failed_provider_ids),
        ("failed_config_ids", failed_config_ids),
    ):
        if supplied is None:
            continue
        if not isinstance(supplied, (list, tuple, set, frozenset)):
            raise ValueError(f"{name} must be a list, tuple, or set of IDs")
        values.extend(list(supplied))

    normalised = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("failed provider IDs must contain only integers")
        normalised.add(value)
    return tuple(sorted(normalised))


def _normalise_budget(value: Any, name: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return parsed


def _normalise_score(score: Any) -> Optional[float]:
    if score is None or isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    parsed = float(score)
    if not math.isfinite(parsed) or parsed < 0 or parsed > 100:
        return None
    return parsed


def _has_code(finding: _Finding, values: set[str], prefixes: Tuple[str, ...] = ()) -> bool:
    for candidate in (finding.code, finding.category):
        if candidate in values or any(candidate.startswith(prefix) for prefix in prefixes):
            return True
    return False


def _is_transport(finding: _Finding) -> bool:
    if finding.category in _TRANSPORT_CATEGORIES:
        return True
    if _has_code(
        finding,
        _TRANSPORT_CODES | _TASK5_TRANSPORT_CODES,
        ("transport.", "transport_"),
    ):
        return True
    if finding.code.startswith(("provider.", "provider_")):
        return any(
            marker in finding.code
            for marker in (
                ".error",
                "_error",
                ".failed",
                "_failed",
                ".timeout",
                "_timeout",
                ".unavailable",
                "_unavailable",
            )
        )
    return False


def _review(
    reason: str,
    content_attempt: int,
    transport_attempt: int,
) -> RetryDecision:
    return RetryDecision(
        RetryAction.REVIEW,
        reason,
        content_attempt,
        transport_attempt,
    )


def decide_retry(
    score: Any,
    findings: Optional[Sequence[Any]] = None,
    content_attempt: int = 1,
    transport_attempt: int = 1,
    failed_provider_ids: Optional[Iterable[Any]] = None,
    accumulated_cost: Any = None,
    budget_limit: Any = None,
    *,
    failed_config_ids: Optional[Iterable[Any]] = None,
) -> RetryDecision:
    """Apply the shared retry matrix.

    Content attempts are consumed only by quality decisions.  Transport/media
    failures retry twice and then enter review, while preserving the content
    attempt counter.  Every review reason is a fixed, non-sensitive token.
    """

    content_attempt = _positive_int(content_attempt, "content_attempt")
    transport_attempt = _positive_int(transport_attempt, "transport_attempt")
    excluded_ids = _normalise_ids(failed_provider_ids, failed_config_ids)
    accumulated = _normalise_budget(accumulated_cost, "accumulated_cost")
    budget = _normalise_budget(budget_limit, "budget_limit")
    normalised_findings = _normalise_findings(findings)

    # Explicit high-priority findings always win over score and counters.
    budget_finding = any(_has_code(item, _BUDGET_CODES) for item in normalised_findings)
    if (accumulated is not None and budget is not None and accumulated >= budget) or budget_finding:
        return _review("budget_exhausted", content_attempt, transport_attempt)

    if any(_has_code(item, _FACT_CODES) for item in normalised_findings):
        return _review("fact_conflict", content_attempt, transport_attempt)

    if any(
        _has_code(
            item,
            _AMBIGUOUS_CODES,
            ("ambiguous.", "ambiguous_", "candidate.ambiguous"),
        )
        for item in normalised_findings
    ):
        return _review("ambiguous_candidates", content_attempt, transport_attempt)

    if any(_has_code(item, _PUBLISH_GATE_CODES) for item in normalised_findings):
        return _review("publish_gate_failed", content_attempt, transport_attempt)

    transport_finding = next(
        (item for item in normalised_findings if _is_transport(item)), None
    )
    if transport_finding is not None:
        if transport_attempt >= 3:
            return _review("max_transport_attempts", content_attempt, transport_attempt)
        return RetryDecision(
            RetryAction.RETRY_TRANSPORT,
            "transport_retry",
            content_attempt,
            transport_attempt + 1,
            excluded_ids,
        )

    if any(_has_code(item, _TASK5_INVALID_CODES) for item in normalised_findings):
        return _review("invalid_score", content_attempt, transport_attempt)

    parsed_score = _normalise_score(score)
    if parsed_score is None:
        return _review("invalid_score", content_attempt, transport_attempt)

    # A third content attempt is never silently accepted, even with a high
    # score or a blocking finding.  The previous attempts remain auditable.
    if content_attempt >= 3:
        return _review("max_content_attempts", content_attempt, transport_attempt)

    quality_error = any(_has_code(item, _QUALITY_CODES) for item in normalised_findings)
    if quality_error:
        return RetryDecision(
            RetryAction.REPAIR_PROMPT,
            "quality_below_threshold",
            content_attempt + 1,
            transport_attempt,
        )

    blocking = any(
        item.blocks_publish or item.severity == "blocking"
        for item in normalised_findings
    )
    if parsed_score >= 80 and not blocking:
        return RetryDecision(
            RetryAction.ACCEPT,
            "accepted",
            content_attempt,
            transport_attempt,
        )

    if blocking:
        return RetryDecision(
            RetryAction.REPAIR_PROMPT,
            "repair_prompt",
            content_attempt + 1,
            transport_attempt,
        )

    if parsed_score >= 65:
        return RetryDecision(
            RetryAction.REPAIR_PROMPT,
            "quality_below_threshold",
            content_attempt + 1,
            transport_attempt,
        )

    return RetryDecision(
        RetryAction.SWITCH_PREMIUM,
        "switch_premium",
        content_attempt + 1,
        transport_attempt,
        excluded_ids,
    )


__all__ = ["RetryAction", "RetryDecision", "decide_retry"]
