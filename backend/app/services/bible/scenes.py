"""场景卡：DB Scene 表 + 分镜 scene 名解析。"""

from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.character import Scene
from ...models.project import Project


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", (name or "").strip().lower())


async def load_scene_cards(db: AsyncSession, project_id: int) -> list[Scene]:
    stmt = select(Scene).where(Scene.project_id == project_id).order_by(Scene.id)
    result = await db.execute(stmt)
    return list(result.scalars().all())


def resolve_scene_card(scene_name: str, cards: list[Scene]) -> Optional[Scene]:
    if not scene_name or not cards:
        return None
    target = _norm(scene_name)
    for card in cards:
        if _norm(card.name) == target:
            return card
    for card in cards:
        if target in _norm(card.name) or _norm(card.name) in target:
            return card
    return None


def scene_prompt_from_card(card: Optional[Scene], scene_name: str = "") -> str:
    if card:
        parts = [f"场景「{card.name}」"]
        if card.location:
            parts.append(f"地点{card.location}")
        if card.time_of_day:
            parts.append(f"时间{card.time_of_day}")
        if card.description:
            parts.append(card.description[:200])
        if card.atmosphere:
            parts.append(f"氛围{card.atmosphere[:120]}")
        return "，".join(parts) + "。保持同一场景布局与光线连续。"
    if scene_name:
        return f"场景「{scene_name}」，保持与前后镜同一空间连续。"
    return ""

def scene_cards_summary(project: Optional[Project], cards: list[Scene]) -> dict:
    return {
        "count": len(cards),
        "names": [c.name for c in cards[:20]],
        "has_cards": len(cards) > 0,
    }