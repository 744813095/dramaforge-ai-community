"""统一交付摘要（漫剧优先，短剧可扩展）。"""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.project import Episode, Project
from ...models.quality_production import ProductionJob
from ..comic.delivery_score import comic_delivery_score
from ..comic.quality_report import build_comic_episode_quality
from .repository import latest_final_report


async def episode_delivery_summary(
    db: AsyncSession,
    episode_id: int,
) -> dict[str, Any]:
    episode = await db.get(Episode, episode_id)
    if not episode:
        raise ValueError("集不存在")
    project = await db.get(Project, episode.project_id)
    mode = getattr(project, "production_mode", "video") if project else "video"

    if mode == "comic":
        quality = await build_comic_episode_quality(db, episode_id)
        # The structural report remains useful for repair prioritisation, but
        # publication readiness comes only from the latest persisted final-file
        # report for this episode's production job.
        owner_id = f"episode:{episode_id}"
        production_job = await db.scalar(
            select(ProductionJob)
            .where(
                ProductionJob.owner_id == owner_id,
                ProductionJob.domain == "comic",
                ProductionJob.is_current.is_(True),
            )
            .order_by(ProductionJob.created_at.desc(), ProductionJob.id.desc())
            .limit(1)
        )
        final_report = (
            await latest_final_report(db, production_job.id)
            if production_job is not None
            else None
        )
        if final_report is not None:
            # Keep the repository's current job-gated readiness view intact
            # while scoring. Re-validating its JSON would re-derive the
            # persisted measurement flag and could discard a later review hold.
            quality["final_media_report"] = final_report
        delivery = comic_delivery_score(quality)
        if final_report is not None:
            quality["final_media_report"] = final_report.model_dump(mode="json")
        quality["delivery_score"] = delivery
        quality["ready_to_publish"] = delivery["ready_to_publish"]
        return {
            "production_mode": "comic",
            "episode_id": episode_id,
            "delivery_score": delivery,
            "ready_to_publish": delivery["ready_to_publish"],
            "quality": quality,
        }

    return {
        "production_mode": "video",
        "episode_id": episode_id,
        "delivery_score": None,
        "ready_to_publish": None,
        "quality": {"note": "短剧交付分请使用 release / autopilot quality_report"},
    }
