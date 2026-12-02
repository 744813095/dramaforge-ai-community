"""Structured dense knowledge-video storyboards (3–6s beats)."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .facts import FactPackage
from .script import KnowledgeScript


VisualType = Literal[
    "concept",
    "steps",
    "comparison",
    "chart",
    "ui_demo",
    "case",
    "number",
    "summary",
]

_VISUAL_CYCLE: list[VisualType] = [
    "concept",
    "steps",
    "comparison",
    "chart",
    "case",
    "number",
    "ui_demo",
    "summary",
]


class KnowledgeShot(BaseModel):
    shot_id: str
    shot_number: int = Field(ge=1)
    narration_segment_ids: list[str] = Field(min_length=1)
    claim_ids: list[str] = Field(default_factory=list)
    visual_type: VisualType
    intent: str
    title: str
    on_screen_text: list[str] = Field(default_factory=list)
    visual_prompt: str
    data: dict = Field(default_factory=dict)
    source_asset_urls: list[str] = Field(default_factory=list)
    planned_duration: float = Field(ge=3, le=6)

    @field_validator("on_screen_text")
    @classmethod
    def clamp_screen_lines(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for line in value or []:
            text = str(line or "").strip()
            if not text:
                continue
            # 24 Chinese characters soft (count codepoints).
            cleaned.append(text[:24])
        return cleaned


class KnowledgeStoryboard(BaseModel):
    title: str
    shots: list[KnowledgeShot] = Field(min_length=1)
    target_duration: float = 90
    unverified: bool = False


class StoryboardValidationError(ValueError):
    pass


def max_consecutive_same_type(shots: list[KnowledgeShot]) -> int:
    best = 0
    run = 0
    prev = None
    for shot in shots:
        if shot.visual_type == prev:
            run += 1
        else:
            run = 1
            prev = shot.visual_type
        best = max(best, run)
    return best


def validate_knowledge_storyboard(board: KnowledgeStoryboard) -> None:
    if not board.shots:
        raise StoryboardValidationError("storyboard has no shots")
    for shot in board.shots:
        if not (3.0 <= float(shot.planned_duration) <= 6.0):
            raise StoryboardValidationError(
                f"shot {shot.shot_id} duration out of 3–6s range"
            )
        for line in shot.on_screen_text:
            if len(line) > 24:
                raise StoryboardValidationError(
                    f"shot {shot.shot_id} on-screen line exceeds 24 chars"
                )
        if shot.visual_type == "ui_demo" and not shot.source_asset_urls:
            raise StoryboardValidationError(
                f"shot {shot.shot_id} ui_demo requires source assets"
            )
    total = sum(float(shot.planned_duration) for shot in board.shots)
    target = float(board.target_duration or 90)
    if target > 0 and abs(total - target) > max(6.0, target * 0.10):
        # Soft for small boards; raise only when far outside 10% and enough shots.
        if len(board.shots) >= 8:
            raise StoryboardValidationError(
                f"planned duration {total:.1f}s not within 10% of target {target:.1f}s"
            )
    if target >= 60:
        types = {shot.visual_type for shot in board.shots}
        if len(types) < 4:
            raise StoryboardValidationError("need at least 4 visual types for 60s+ videos")
        if max_consecutive_same_type(board.shots) > 2:
            raise StoryboardValidationError("more than two consecutive same visual types")


def _choose_visual_type(index: int, purpose: str, has_assets: bool) -> VisualType:
    if purpose == "hook":
        return "concept"
    if purpose == "summary" or purpose == "action":
        return "summary"
    if purpose == "example":
        return "case"
    visual = _VISUAL_CYCLE[index % len(_VISUAL_CYCLE)]
    if visual == "ui_demo" and not has_assets:
        return "concept"
    return visual


def generate_knowledge_storyboard(
    script: KnowledgeScript,
    fact_package: Optional[FactPackage] = None,
    *,
    duration: float = 90.0,
    source_asset_urls: Optional[list[str]] = None,
    unverified: bool = False,
) -> KnowledgeStoryboard:
    """Build a dense 3–6s storyboard from grounded narration segments."""
    assets = [str(u) for u in (source_asset_urls or []) if str(u).strip()]
    segments = list(script.segments)
    if not segments:
        raise StoryboardValidationError("script has no segments")

    # Aim for ~4.5s per shot; clamp shot count for density.
    target = max(60.0, float(duration or 90.0))
    desired = max(int(round(target / 4.5)), len(segments), 15 if target >= 60 else len(segments))
    # Expand by splitting long segments into repeated beats with varied visuals.
    expanded: list[tuple[Any, int]] = []
    i = 0
    while len(expanded) < desired:
        seg = segments[i % len(segments)]
        expanded.append((seg, len(expanded)))
        i += 1
        if i > desired * 3:
            break

    beat = max(3.0, min(6.0, target / max(len(expanded), 1)))
    # Nudge durations so total is close to target.
    base = round(beat, 2)
    shots: list[KnowledgeShot] = []
    for index, (segment, _) in enumerate(expanded, start=1):
        visual = _choose_visual_type(index - 1, segment.purpose, bool(assets))
        if visual == "ui_demo" and not assets:
            visual = "concept"
            data = {"schematic": True}
            asset_urls: list[str] = []
        else:
            data = {}
            asset_urls = list(assets[:3]) if visual == "ui_demo" else []
        title = segment.text[:18] or f"镜头{index}"
        shots.append(
            KnowledgeShot(
                shot_id=f"ks-{index}",
                shot_number=index,
                narration_segment_ids=[segment.segment_id],
                claim_ids=list(segment.claim_ids),
                visual_type=visual,
                intent=segment.text[:80],
                title=title,
                on_screen_text=[segment.text[:24]],
                visual_prompt=f"{visual} educational slide: {segment.text[:100]}",
                data=data,
                source_asset_urls=asset_urls,
                planned_duration=base,
            )
        )

    # Adjust last shot duration to pull total closer to target without leaving 3–6.
    total = sum(s.planned_duration for s in shots)
    delta = target - total
    if shots and abs(delta) >= 0.5:
        adjusted = min(6.0, max(3.0, shots[-1].planned_duration + delta))
        shots[-1] = shots[-1].model_copy(update={"planned_duration": round(adjusted, 2)})

    board = KnowledgeStoryboard(
        title=script.title,
        shots=shots,
        target_duration=target,
        unverified=unverified,
    )
    validate_knowledge_storyboard(board)
    return board


def storyboard_to_legacy_shots(board: KnowledgeStoryboard) -> list[dict[str, Any]]:
    """Convert structured storyboard into the list[dict] shape used by render."""
    legacy: list[dict[str, Any]] = []
    for shot in board.shots:
        legacy.append(
            {
                "shot_id": shot.shot_id,
                "shot_number": shot.shot_number,
                "title": shot.title,
                "intent": shot.intent,
                "visual_type": shot.visual_type,
                "visual_prompt": shot.visual_prompt,
                "on_screen_text": list(shot.on_screen_text),
                "narration": " ".join(shot.on_screen_text),
                "claim_ids": list(shot.claim_ids),
                "duration": shot.planned_duration,
                "planned_duration": shot.planned_duration,
                "data": dict(shot.data),
                "source_asset_urls": list(shot.source_asset_urls),
            }
        )
    return legacy


__all__ = [
    "KnowledgeShot",
    "KnowledgeStoryboard",
    "StoryboardValidationError",
    "generate_knowledge_storyboard",
    "max_consecutive_same_type",
    "storyboard_to_legacy_shots",
    "validate_knowledge_storyboard",
]
