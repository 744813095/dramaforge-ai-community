"""漫剧运营看板 KPI。"""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import STORAGE_DIR
from ...models.project import Episode, Project
from .delivery_score import comic_delivery_score
from .quality_report import build_comic_episode_quality


async def comic_dashboard(db: AsyncSession, project_id: Optional[int] = None) -> dict[str, Any]:
    stmt = select(Project).where(Project.production_mode == "comic")
    if project_id:
        stmt = stmt.where(Project.id == project_id)
    projects = list((await db.execute(stmt)).scalars().all())

    total_episodes = 0
    composed = 0
    scores: list[int] = []
    publish_ready = 0
    per_project: list[dict] = []

    for proj in projects:
        ep_stmt = select(Episode).where(Episode.project_id == proj.id).order_by(Episode.episode_number)
        episodes = list((await db.execute(ep_stmt)).scalars().all())
        proj_composed = 0
        proj_scores: list[int] = []
        proj_ready = 0
        for ep in episodes:
            total_episodes += 1
            mp4 = STORAGE_DIR / "exports" / f"comic_episode_{ep.id}" / "episode.mp4"
            if mp4.exists():
                composed += 1
                proj_composed += 1
            try:
                q = await build_comic_episode_quality(db, ep.id)
                ds = comic_delivery_score(q)
                s = int(ds.get("score") or 0)
                scores.append(s)
                proj_scores.append(s)
                if ds.get("ready_to_publish"):
                    publish_ready += 1
                    proj_ready += 1
            except ValueError:
                pass
        avg = round(sum(proj_scores) / len(proj_scores), 1) if proj_scores else 0
        per_project.append({
            "project_id": proj.id,
            "title": proj.title,
            "episode_count": len(episodes),
            "composed_count": proj_composed,
            "average_delivery_score": avg,
            "publish_ready_count": proj_ready,
        })

    avg_all = round(sum(scores) / len(scores), 1) if scores else 0
    ready_rate = round(publish_ready / max(1, total_episodes) * 100, 1)

    return {
        "comic_project_count": len(projects),
        "total_episodes": total_episodes,
        "composed_episodes": composed,
        "average_delivery_score": avg_all,
        "publish_ready_rate_pct": ready_rate,
        "publish_ready_count": publish_ready,
        "projects": per_project,
    }