"""Structured 3–6 second visual storyboard planning for knowledge videos."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


VisualForm = Literal["slide", "chart", "diagram", "broll", "screencast"]


class KnowledgeBeat(BaseModel):
    beat_id: str
    claim_ids: list[str] = Field(default_factory=list)
    visual_form: VisualForm = "slide"
    duration_seconds: float = Field(default=4.0, ge=3.0, le=6.0)
    on_screen_text: str = ""
    visual_prompt: str = ""
    intent: str = ""


def plan_knowledge_storyboard(
    narration_lines: list[dict[str, Any]],
    *,
    target_duration: float = 90.0,
) -> list[KnowledgeBeat]:
    """One beat per narration line, clamped to 3–6s, mixed visual forms."""
    forms: list[VisualForm] = ["slide", "diagram", "chart", "broll", "screencast"]
    beats: list[KnowledgeBeat] = []
    if not narration_lines:
        return [
            KnowledgeBeat(
                beat_id="b1",
                claim_ids=[],
                visual_form="slide",
                duration_seconds=4.0,
                on_screen_text="知识点",
                visual_prompt="clean educational title card",
                intent="opening",
            )
        ]
    n = len(narration_lines)
    base = max(3.0, min(6.0, float(target_duration) / max(n, 1)))
    for index, line in enumerate(narration_lines):
        text = str(line.get("text") or "").strip()
        claim_id = str(line.get("claim_id") or "")
        form = forms[index % len(forms)]
        beats.append(
            KnowledgeBeat(
                beat_id=f"b{index + 1}",
                claim_ids=[claim_id] if claim_id else [],
                visual_form=form,
                duration_seconds=round(base, 2),
                on_screen_text=text[:48],
                visual_prompt=f"{form} visual for: {text[:120]}",
                intent=text[:80] or f"beat {index + 1}",
            )
        )
    return beats


__all__ = ["KnowledgeBeat", "plan_knowledge_storyboard"]
