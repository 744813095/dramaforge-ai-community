"""漫剧：批量补齐角色立绘。"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...ai.manager import AIManager
from ...models.character import Character
from ..media.constants import COMIC_IMAGE_SIZE


async def generate_portraits_for_project(
    db: AsyncSession,
    project_id: int,
    *,
    character_ids: Optional[list[int]] = None,
    skip_existing: bool = True,
    targets: Optional[list] = None,
) -> dict:
    from ...api.characters import (
        _build_image_prompt,
        _character_image_preview_url,
        _persist_portrait,
    )
    from ...services import character_guard as guard

    stmt = select(Character).where(Character.project_id == project_id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    chars = list(result.scalars().all())
    if character_ids:
        id_set = set(character_ids)
        chars = [c for c in chars if c.id in id_set]

    # P0-B §4.4: 每 target 先 guard；locked 角色整笔拒绝（GuardError 冒泡 → 409）。
    target_map = {t.character_id: t for t in (targets or [])}
    for char in chars:
        if skip_existing and char.image_url:
            continue
        t = target_map.get(char.id)
        await guard.guard_sheet_writable(
            db,
            char.id,
            expected_sheet_revision=t.expected_sheet_revision if t else None,
            expected_row_version=t.expected_row_version if t else None,
        )

    manager = AIManager(db)
    provider = await manager.get_image_provider()

    generated = 0
    skipped = 0
    errors: list[str] = []
    out_chars: list[dict] = []

    for char in chars:
        if skip_existing and char.image_url:
            skipped += 1
            continue
        try:
            prompt = _build_image_prompt(char)
            # provider→localize→hash→record_provenance(character_portrait)→CAS。
            local_url, _artifact_id, _sha, _rv = await _persist_portrait(db, char, prompt, provider)
            generated += 1
            out_chars.append({
                "character_id": char.id,
                "name": char.name,
                "image_url": local_url,
                "image_preview_url": _character_image_preview_url(char),
            })
            await db.commit()
        except Exception as e:
            await db.rollback()
            errors.append(f"{char.name}: {str(e)[:80]}")

    return {
        "project_id": project_id,
        "generated": generated,
        "skipped": skipped,
        "errors": errors,
        "characters": out_chars,
    }