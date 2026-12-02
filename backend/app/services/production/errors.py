"""Stable production error categories and retry-accounting metadata."""

import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence


class ErrorCategory(str, Enum):
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    GENERATION_TIMEOUT = "generation_timeout"
    MEDIA_INVALID = "media_invalid"
    QUALITY_BELOW_THRESHOLD = "quality_below_threshold"
    BUDGET_EXHAUSTED = "budget_exhausted"
    FACT_CONFLICT = "fact_conflict"
    PUBLISH_GATE_FAILED = "publish_gate_failed"


def _context_with(
    context: Optional[Mapping[str, Any]], **values: Any
) -> Dict[str, Any]:
    result = copy.deepcopy(dict(context or {}))
    for key, value in values.items():
        if value is not None:
            result[key] = copy.deepcopy(value)
    return result


@dataclass(frozen=True)
class ProductionError(Exception):
    code: ErrorCategory
    message: str
    context: Dict[str, Any] = field(default_factory=dict)
    consumes_content_attempt: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "context", copy.deepcopy(dict(self.context)))

    def __str__(self) -> str:
        return self.message

    @classmethod
    def provider_unavailable(
        cls,
        provider: str,
        *,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.PROVIDER_UNAVAILABLE,
            "provider is unavailable",
            _context_with(context, provider=provider),
            False,
        )

    @classmethod
    def provider_timeout(
        cls,
        provider: str,
        *,
        timeout_seconds: Optional[float] = None,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.GENERATION_TIMEOUT,
            "provider generation timed out",
            _context_with(
                context,
                provider=provider,
                timeout_seconds=timeout_seconds,
            ),
            False,
        )

    @classmethod
    def generation_timeout(
        cls,
        provider: str,
        *,
        timeout_seconds: Optional[float] = None,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls.provider_timeout(
            provider,
            timeout_seconds=timeout_seconds,
            context=context,
        )

    @classmethod
    def media_invalid(
        cls,
        reason: str,
        *,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.MEDIA_INVALID,
            "generated media is invalid",
            _context_with(context, reason=reason),
            False,
        )

    @classmethod
    def quality_below_threshold(
        cls,
        score: float,
        *,
        threshold: float = 80,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.QUALITY_BELOW_THRESHOLD,
            "content quality is below threshold",
            _context_with(context, score=score, threshold=threshold),
            True,
        )

    @classmethod
    def budget_exhausted(
        cls,
        accumulated_cost: Optional[float] = None,
        *,
        budget_limit: Optional[float] = None,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.BUDGET_EXHAUSTED,
            "production budget is exhausted",
            _context_with(
                context,
                accumulated_cost=accumulated_cost,
                budget_limit=budget_limit,
            ),
            False,
        )

    @classmethod
    def fact_conflict(
        cls,
        conflict: str,
        *,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.FACT_CONFLICT,
            "source facts conflict",
            _context_with(context, conflict=conflict),
            True,
        )

    @classmethod
    def publish_gate_failed(
        cls,
        *,
        findings: Optional[Sequence[Mapping[str, Any]]] = None,
        components: Optional[Sequence[str]] = None,
        repair_stage: Optional[str] = None,
        context: Optional[Mapping[str, Any]] = None,
    ) -> "ProductionError":
        return cls(
            ErrorCategory.PUBLISH_GATE_FAILED,
            "publish gate failed",
            _context_with(
                context,
                findings=list(findings) if findings is not None else None,
                components=list(components) if components is not None else None,
                repair_stage=repair_stage,
            ),
            False,
        )
