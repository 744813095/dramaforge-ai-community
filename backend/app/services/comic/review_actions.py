"""Execute comic-domain review decisions and schedule local resume runs."""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.storyboard import Storyboard
from ..production.artifacts import adopt_artifact, invalidate_dependents
from .production_state import create_run, mark_downstream_stale


async def execute_comic_review_action(
    db: AsyncSession,
    review_item: Any,
    action: str,
    *,
    selected_artifact: Any = None,
    episode_id: Optional[int] = None,
) -> dict[str, Any]:
    """Apply accept/regenerate/abandon style actions for comic shots.

    Accepting an image updates the storyboard still, invalidates that shot's clip
    and episode final, and schedules a selected clip run for only that shot.
    Accepting a clip updates ``video_url`` and schedules compose only.
    """
    action_name = str(action or "").strip().lower()
    shot_id = str(getattr(review_item, "shot_id", "") or "")
    artifact = selected_artifact
    if artifact is None:
        artifact_id = getattr(review_item, "current_artifact_id", None)
        if artifact_id and hasattr(db, "get"):
            from ...models.quality_production import ArtifactVersion

            artifact = await db.get(ArtifactVersion, artifact_id)

    kind = str(getattr(artifact, "kind", "") or getattr(review_item, "artifact_kind", "") or "")
    shot_number = _shot_number(review_item, artifact, shot_id)
    owner = str(getattr(review_item, "owner_id", "") or "")
    if episode_id is None and owner.startswith("episode:"):
        try:
            episode_id = int(owner.split(":", 1)[1])
        except ValueError:
            episode_id = None

    scheduled = {"images": [], "clips": [], "compose": False}
    preserved_clip_shots: list[int] = []

    if action_name in {"accept", "accept_candidate"}:
        media_kinds = {"shot_image", "image", "shot_video", "local_clip", "clip"}
        if kind not in media_kinds:
            raise ValueError(
                f"cannot accept non-media artifact kind {kind!r} onto storyboard "
                "(snapshot packages are not media)"
            )
        url = getattr(artifact, "path", None) or getattr(artifact, "url", None)
        url_text = str(url or "")
        if not (
            url_text.startswith("/storage/") or url_text.startswith("https://")
        ):
            raise ValueError(
                "accept requires a /storage/ or https media URL "
                f"(got {url_text[:80]!r})"
            )
        if episode_id is not None and shot_number is not None:
            storyboard = await _load_storyboard(db, episode_id, shot_number, shot_id)
            all_shots = await _all_shot_numbers(db, episode_id)
            if kind in {"shot_image", "image"}:
                if storyboard is not None:
                    storyboard.first_frame_image = url_text
                    storyboard.status = "image_ready"
                if getattr(artifact, "id", None):
                    await adopt_artifact(db, str(artifact.id))
                await mark_downstream_stale(
                    db,
                    episode_id,
                    "images",
                    shot_numbers=[shot_number],
                    reason="审核接受分镜图片",
                )
                await create_run(
                    db,
                    episode_id,
                    "clips",
                    scope="selected",
                    shot_numbers=[shot_number],
                    mode="local",
                )
                scheduled["clips"] = [shot_number]
                scheduled["compose"] = True
                preserved_clip_shots = [n for n in all_shots if n != shot_number]
            elif kind in {"shot_video", "local_clip", "clip"}:
                if storyboard is not None:
                    storyboard.video_url = url_text
                    storyboard.status = "video_ready"
                if getattr(artifact, "id", None):
                    await adopt_artifact(db, str(artifact.id))
                await mark_downstream_stale(
                    db,
                    episode_id,
                    "clips",
                    shot_numbers=[shot_number],
                    reason="审核接受镜头视频",
                )
                await create_run(db, episode_id, "compose", scope="all")
                scheduled["compose"] = True
                preserved_clip_shots = list(all_shots)
        try:
            review_item.status = "resolved"
            review_item.resolution = "accepted"
        except Exception:
            pass
    elif action_name in {"regenerate", "edit_prompt", "switch_model"}:
        try:
            review_item.status = "resolved"
            review_item.resolution = action_name
        except Exception:
            pass
        if episode_id is not None and shot_number is not None:
            stage = "images" if kind in {"shot_image", "image", ""} else "clips"
            await create_run(
                db,
                episode_id,
                stage,
                scope="selected",
                shot_numbers=[shot_number],
                parameters={"force": True, "from_review": True, "action": action_name},
            )
            scheduled[stage] = [shot_number]
            if stage == "images":
                scheduled["clips"] = [shot_number]
            scheduled["compose"] = True
    elif action_name in {"abandon", "reject"}:
        try:
            review_item.status = "resolved"
            review_item.resolution = "abandoned"
        except Exception:
            pass
    else:
        raise ValueError(f"unsupported comic review action: {action_name}")

    return {
        "action": action_name,
        "shot_number": shot_number,
        "scheduled": scheduled,
        "preserved_clip_shots": preserved_clip_shots,
        "review_status": getattr(review_item, "status", None),
    }


def _shot_number(review_item: Any, artifact: Any, shot_id: str) -> Optional[int]:
    for source in (review_item, artifact):
        value = getattr(source, "shot_number", None)
        if isinstance(value, int):
            return value
        params = getattr(source, "parameters", None) or {}
        if isinstance(params, dict) and isinstance(params.get("shot_number"), int):
            return int(params["shot_number"])
    if shot_id.isdigit():
        return int(shot_id)
    return None


async def _load_storyboard(
    db: AsyncSession,
    episode_id: int,
    shot_number: Optional[int],
    shot_id: str,
) -> Optional[Storyboard]:
    if shot_id.isdigit():
        row = await db.get(Storyboard, int(shot_id))
        if row is not None:
            return row
    if shot_number is None:
        return None
    return await db.scalar(
        select(Storyboard).where(
            Storyboard.episode_id == episode_id,
            Storyboard.shot_number == shot_number,
        )
    )


async def _all_shot_numbers(db: AsyncSession, episode_id: int) -> list[int]:
    rows = list(
        (
            await db.execute(
                select(Storyboard.shot_number)
                .where(Storyboard.episode_id == episode_id)
                .order_by(Storyboard.shot_number)
            )
        )
        .scalars()
        .all()
    )
    return [int(item) for item in rows]


__all__ = ["execute_comic_review_action"]
