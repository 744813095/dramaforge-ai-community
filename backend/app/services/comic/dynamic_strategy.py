"""Risk-based local motion vs premium image-to-video routing for comic shots."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

StrategyName = Literal["local_motion", "premium_i2v", "stable_still_candidate"]
ReviewIntensity = Literal["low", "medium", "high"]


class DynamicStrategyDecision(BaseModel):
    strategy: StrategyName
    review_intensity: ReviewIntensity = "medium"
    reasons: list[str] = Field(default_factory=list)
    frame_sample_count: int = 3


_HIGH_RISK_INTENTS = (
    "争吵",
    "冲突",
    "爆发",
    "情绪失控",
    "对峙",
    "打斗",
    "追",
    "跑",
    "揭穿",
    "反转",
    "conflict",
    "fight",
    "argue",
    "reveal",
)

_HAND_OR_CONTACT = (
    "手",
    "握",
    "抓",
    "抱",
    "贴脸",
    "特写手",
    "手机",
    "close-up hand",
    "hand",
    "embrace",
    "contact",
)

_ENVIRONMENT_HINTS = (
    "建立",
    "空镜",
    "环境",
    "街道",
    "雨夜",
    "远景",
    "establishing",
    "environment",
    "insert",
    "transition",
)


def _text(package: Any) -> str:
    parts = [
        str(getattr(package, "intent", "") or ""),
        str(getattr(package, "visual_prompt", "") or ""),
        str(getattr(package, "visual_type", "") or ""),
        str(getattr(package, "spoken_text", "") or ""),
    ]
    return " ".join(parts).lower()


def _key_reasons(key_shot: Any) -> list[str]:
    if key_shot is None:
        return []
    if isinstance(key_shot, dict):
        if not key_shot.get("is_key", True if key_shot.get("reasons") else False):
            return []
        return [str(item) for item in (key_shot.get("reasons") or [])]
    if not bool(getattr(key_shot, "is_key", False)):
        return []
    return [str(item) for item in (getattr(key_shot, "reasons", None) or [])]


def choose_dynamic_strategy(
    package: Any,
    key_shot: Any = None,
    character_count: int = 0,
) -> DynamicStrategyDecision:
    """Select local motion, premium I2V, or stable-still fallback candidate."""
    text = _text(package)
    visual_type = str(getattr(package, "visual_type", "") or "").lower()
    reasons: list[str] = []
    key_reasons = _key_reasons(key_shot)
    reasons.extend(f"key:{item}" for item in key_reasons)

    high_risk_key = any(
        item in {"opening", "conflict", "emotion", "action", "reveal", "cliffhanger"}
        for item in key_reasons
    )
    multi_character = int(character_count or 0) >= 2
    if multi_character:
        reasons.append("multi_character")
    hand_or_contact = any(token in text for token in _HAND_OR_CONTACT)
    if hand_or_contact:
        reasons.append("hand_or_body_contact")
    intent_risk = any(token in text for token in _HIGH_RISK_INTENTS)
    if intent_risk:
        reasons.append("high_risk_intent")

    environment_like = (
        visual_type in {"wide", "environment", "full"}
        or any(token in text for token in _ENVIRONMENT_HINTS)
    ) and int(character_count or 0) == 0

    force_high = multi_character or hand_or_contact or high_risk_key or intent_risk
    if force_high and not environment_like:
        return DynamicStrategyDecision(
            strategy="premium_i2v",
            review_intensity="high",
            reasons=reasons or ["premium_risk"],
            frame_sample_count=5,
        )

    if environment_like and not high_risk_key:
        return DynamicStrategyDecision(
            strategy="local_motion",
            review_intensity="low",
            reasons=reasons + ["environment_or_insert"],
            frame_sample_count=3,
        )

    if high_risk_key or intent_risk:
        return DynamicStrategyDecision(
            strategy="premium_i2v",
            review_intensity="high" if force_high else "medium",
            reasons=reasons or ["key_or_intent"],
            frame_sample_count=5 if force_high else 3,
        )

    return DynamicStrategyDecision(
        strategy="local_motion",
        review_intensity="medium",
        reasons=reasons or ["default_local_motion"],
        frame_sample_count=3,
    )


def stable_still_fallback_decision(
    *,
    accepted_image_strong: bool,
    i2v_exhausted: bool,
) -> Optional[DynamicStrategyDecision]:
    """When premium I2V fails but the still is strong, allow scored local still motion."""
    if not (accepted_image_strong and i2v_exhausted):
        return None
    return DynamicStrategyDecision(
        strategy="stable_still_candidate",
        review_intensity="medium",
        reasons=["i2v_exhausted", "strong_still"],
        frame_sample_count=3,
    )


__all__ = [
    "DynamicStrategyDecision",
    "choose_dynamic_strategy",
    "stable_still_fallback_decision",
]
