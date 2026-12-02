"""漫剧分镜轻量修复：不调 LLM，重跑 enrich + prompt。"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ...models.character import Character
from ...models.project import Episode, Project
from ...models.storyboard import Storyboard
from ...services.bible.scenes import load_scene_cards
from ...services.bible.series import get_series_bible
from .quality import resolve_comic_style, shots_from_enriched_breakdown


async def repair_episode_storyboards(
    db: AsyncSession,
    episode_id: int,
    *,
    max_scene_transitions: int = 3,
    rebuild_image_prompts: bool = True,
    style: Optional[str] = None,
    stale_shot_numbers: Optional[list[int]] = None,
) -> dict:
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")
    project = await db.get(Project, ep.project_id)
    style = style or resolve_comic_style(project)

    stmt = (
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
        .options(selectinload(Storyboard.characters))
    )
    result = await db.execute(stmt)
    storyboards = list(result.scalars().all())
    if not storyboards:
        return {
            "episode_id": episode_id,
            "repaired": 0,
            "provider_calls": 0,
            "stale_shot_numbers": list(stale_shot_numbers or []),
            "message": "无分镜",
        }

    char_stmt = select(Character).where(Character.project_id == ep.project_id).order_by(Character.sort_order)
    char_result = await db.execute(char_stmt)
    characters = list(char_result.scalars().all())
    bible = get_series_bible(project)
    scene_cards = await load_scene_cards(db, ep.project_id)

    anchor = bible.get("protagonist_lock") or ""
    if not anchor:
        anchor = next((c.name for c in characters if c.role_type == "protagonist"), "")

    raw = []
    for sb in storyboards:
        scene_name = ""
        if sb.scene_id:
            for card in scene_cards:
                if card.id == sb.scene_id:
                    scene_name = card.name
                    break
        raw.append({
            "description": sb.description or "",
            "shot_type": sb.shot_type or "中景",
            "movement": sb.movement or "固定",
            "dialogue": sb.dialogue or "",
            "scene": scene_name or "同一连续场景",
            "characters": [c.name for c in sb.characters],
            "beat": None,
            "emotion": None,
        })

    compiled_shots = shots_from_enriched_breakdown(
        raw,
        characters=characters,
        style=style,
        anchor_character=anchor,
        project=project,
        scene_cards=scene_cards,
        max_scene_transitions=max_scene_transitions,
    )

    stale = set(stale_shot_numbers or [])
    for sb, row in zip(storyboards, compiled_shots):
        if row.get("scene_id") is not None:
            sb.scene_id = row["scene_id"]
        sb.description = row["description"]
        if rebuild_image_prompts:
            sb.image_prompt = row["image_prompt"]
        sb.video_prompt = row["video_prompt"]
        sb.shot_type = row["shot_type"]
        sb.movement = row["movement"]
        sb.motion = row["motion"]
        sb.duration = row["duration"]
        if sb.shot_number in stale:
            sb.status = "image_stale"

    await db.commit()
    return {
        "episode_id": episode_id,
        "repaired": len(compiled_shots),
        "shots": len(storyboards),
        "provider_calls": 0,
        "stale_shot_numbers": list(stale_shot_numbers or []),
        "continuity_hint": "已重跑场景连续与 image/video prompt",
    }
