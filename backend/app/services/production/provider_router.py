"""Quality-first selection of configured AI providers."""

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import FrozenSet, List, Optional, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.task import AIConfig


@dataclass(frozen=True)
class ProviderRequest:
    service_type: str
    domain: str
    required_capabilities: List[str] = field(default_factory=list)
    quality_tier: str = "premium"
    excluded_config_ids: List[int] = field(default_factory=list)
    max_estimated_cost: Optional[float] = None


@dataclass(frozen=True)
class RouteDecision:
    config_id: int
    config_name: str
    provider: str
    model: str
    estimated_cost: float
    quality_tier: str
    historical_pass_rate: float
    reason: str


class ProviderRouteError(RuntimeError):
    """Raised when no configured provider can satisfy a request."""


@dataclass(frozen=True)
class _ValidatedRequest:
    service_type: str
    domain: str
    required_capabilities: FrozenSet[str]
    quality_tier: str
    quality_tier_normalized: bool
    excluded_config_ids: FrozenSet[int]
    max_estimated_cost: Optional[float]


def _quality_tier(value: object) -> Tuple[str, bool]:
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"premium", "standard"}:
            return normalized, normalized != value
    return "standard", True


def _finite_nonnegative_number(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


def _historical_pass_rate(value: object) -> Tuple[float, bool]:
    parsed = _finite_nonnegative_number(value)
    if parsed is None or parsed > 1:
        return 0.0, False
    return parsed, True


def _request_string_set(value: object, field_name: str) -> FrozenSet[str]:
    if not isinstance(value, (list, tuple, set)):
        raise ProviderRouteError(
            f"{field_name} must be a list, tuple, or set of non-empty strings"
        )
    normalized = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ProviderRouteError(
                f"{field_name} must contain only non-empty strings"
            )
        normalized.add(item.strip().casefold())
    return frozenset(normalized)


def _metadata_string_set(params: dict, key: str) -> Tuple[Set[str], bool]:
    if key not in params:
        return set(), True
    value = params[key]
    if not isinstance(value, (list, tuple, set)):
        return set(), False
    normalized = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return set(), False
        normalized.add(item.strip().casefold())
    return normalized, True


def _validate_request(request: ProviderRequest) -> _ValidatedRequest:
    if not isinstance(request.service_type, str) or not request.service_type.strip():
        raise ProviderRouteError("service_type must be a non-empty string")
    if not isinstance(request.domain, str) or not request.domain.strip():
        raise ProviderRouteError("domain must be a non-empty string")

    required_capabilities = _request_string_set(
        request.required_capabilities,
        "required_capabilities",
    )
    if not isinstance(request.excluded_config_ids, (list, tuple, set)):
        raise ProviderRouteError(
            "excluded_config_ids must be a list, tuple, or set of integers"
        )
    excluded_config_ids = set()
    for config_id in request.excluded_config_ids:
        if isinstance(config_id, bool) or not isinstance(config_id, int):
            raise ProviderRouteError(
                "excluded_config_ids must contain only integer configuration IDs"
            )
        excluded_config_ids.add(config_id)

    max_cost = request.max_estimated_cost
    if max_cost is not None:
        parsed_max_cost = _finite_nonnegative_number(max_cost)
        if parsed_max_cost is None:
            raise ProviderRouteError(
                "max_estimated_cost must be a finite non-negative number"
            )
        max_cost = parsed_max_cost

    requested_tier, tier_normalized = _quality_tier(request.quality_tier)
    return _ValidatedRequest(
        service_type=request.service_type,
        domain=request.domain.strip().casefold(),
        required_capabilities=required_capabilities,
        quality_tier=requested_tier,
        quality_tier_normalized=tier_normalized,
        excluded_config_ids=frozenset(excluded_config_ids),
        max_estimated_cost=max_cost,
    )


class ProviderRouter:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def route(self, request: ProviderRequest) -> RouteDecision:
        validated = _validate_request(request)
        result = await self.db.execute(
            select(AIConfig)
            .where(AIConfig.service_type == validated.service_type)
            .order_by(AIConfig.id.asc())
        )
        ranked = []
        rejected = Counter()

        for config in result.scalars().all():
            if config.id in validated.excluded_config_ids:
                rejected["excluded_config_id"] += 1
                continue
            if config.extra_params is None:
                params = {}
            elif isinstance(config.extra_params, dict):
                params = config.extra_params
            else:
                rejected["malformed_extra_params"] += 1
                continue

            if "enabled" in params and not isinstance(params["enabled"], bool):
                rejected["malformed_enabled"] += 1
                continue
            if params.get("enabled", True) is False:
                rejected["disabled"] += 1
                continue

            capabilities, capabilities_valid = _metadata_string_set(
                params, "capabilities"
            )
            if not capabilities_valid:
                rejected["malformed_capabilities"] += 1
                continue
            domains, domains_valid = _metadata_string_set(params, "domains")
            if not domains_valid:
                rejected["malformed_domains"] += 1
                continue
            if not validated.required_capabilities.issubset(capabilities):
                rejected["capabilities_mismatch"] += 1
                continue
            if domains and validated.domain not in domains:
                rejected["domain_mismatch"] += 1
                continue

            tier, config_tier_normalized = _quality_tier(
                params.get("quality_tier")
            )
            pass_rate, pass_rate_known = _historical_pass_rate(
                params.get("historical_pass_rate")
            )
            cost_known = "estimated_cost" in params
            estimated_cost = 0.0
            if cost_known:
                parsed_cost = _finite_nonnegative_number(params.get("estimated_cost"))
                if parsed_cost is None:
                    rejected["invalid_estimated_cost"] += 1
                    continue
                estimated_cost = parsed_cost
            if validated.max_estimated_cost is not None and (
                not cost_known or estimated_cost > validated.max_estimated_cost
            ):
                rejected[
                    "unknown_cost_for_budget" if not cost_known else "over_budget"
                ] += 1
                continue

            ranked.append(
                {
                    "config": config,
                    "capabilities": capabilities,
                    "domains": domains,
                    "quality_tier": tier,
                    "config_tier_normalized": config_tier_normalized,
                    "tier_matches": tier == validated.quality_tier,
                    "historical_pass_rate": pass_rate,
                    "pass_rate_known": pass_rate_known,
                    "priority": config.priority or 0,
                    "estimated_cost": estimated_cost,
                    "cost_known": cost_known,
                }
            )

        ranked.sort(
            key=lambda item: (
                item["tier_matches"],
                item["historical_pass_rate"],
                item["priority"],
                -(
                    item["estimated_cost"]
                    if item["cost_known"]
                    else float("inf")
                ),
                -item["config"].id,
            ),
            reverse=True,
        )
        if not ranked:
            rejection_summary = ", ".join(
                f"{reason}={count}" for reason, count in sorted(rejected.items())
            ) or "none"
            raise ProviderRouteError(
                "No configured provider satisfies "
                f"service_type={validated.service_type}, domain={validated.domain}, "
                f"required_capabilities={sorted(validated.required_capabilities)}, "
                f"excluded_config_ids={sorted(validated.excluded_config_ids)}, "
                f"max_estimated_cost={validated.max_estimated_cost}; "
                f"rejected: {rejection_summary}"
            )

        selected = ranked[0]
        config = selected["config"]
        capability_text = (
            ",".join(sorted(validated.required_capabilities)) or "none-required"
        )
        available_capabilities = (
            ",".join(sorted(selected["capabilities"])) or "none-declared"
        )
        domain_match = "explicit-domain-match" if selected["domains"] else "universal"
        cost_text = (
            f"{selected['estimated_cost']:.6f}"
            if selected["cost_known"]
            else "unknown"
        )
        pass_rate_text = (
            f"{selected['historical_pass_rate']:.3f}"
            if selected["pass_rate_known"]
            else "unknown(defaulted_to=0.000)"
        )
        tier_matches = selected["tier_matches"]
        downgrade = ""
        if (
            validated.quality_tier == "premium"
            and selected["quality_tier"] != "premium"
        ):
            premium_available = any(
                item["quality_tier"] == "premium" for item in ranked
            )
            downgrade = "; downgrade=premium->standard"
            if not premium_available:
                downgrade += " (no capable premium route after hard filters)"
        reason = (
            f"selected config_id={config.id}, config_name={config.name}, "
            f"provider={config.provider}, model={config.model or ''}; "
            f"service_type={validated.service_type}; domain={validated.domain} "
            f"({domain_match}); capabilities={capability_text} "
            f"(required subset of available={available_capabilities}); "
            f"quality_tier={selected['quality_tier']}; "
            f"config_tier_normalized={str(selected['config_tier_normalized']).lower()}; "
            f"requested_tier={validated.quality_tier}; "
            "request_tier_normalized="
            f"{str(validated.quality_tier_normalized).lower()}; "
            f"tier_match={str(tier_matches).lower()}{downgrade}; "
            "ranking basis=quality_tier_match > historical_pass_rate > priority > "
            "lower_estimated_cost > config_id; "
            f"historical_pass_rate={pass_rate_text}; priority={selected['priority']}; "
            f"estimated_cost={cost_text}; deterministic_tie_break=config_id"
        )
        return RouteDecision(
            config_id=config.id,
            config_name=config.name,
            provider=config.provider,
            model=config.model or "",
            estimated_cost=selected["estimated_cost"],
            quality_tier=selected["quality_tier"],
            historical_pass_rate=selected["historical_pass_rate"],
            reason=reason,
        )
