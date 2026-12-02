"""同一剧本：漫剧成片 vs 短剧 video 管线对比任务（数据验）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import STORAGE_DIR
from ...models.project import Episode, Project
from ...models.storyboard import Storyboard
from .pipeline import ComicPipelineOptions, run_comic_episode_pipeline
from .retention import estimate_retention_proxy


def _reports_dir() -> Path:
    d = STORAGE_DIR / "reports" / "ab_compare"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def run_comic_arm(
    db: AsyncSession,
    episode_id: int,
    *,
    opts: Optional[ComicPipelineOptions] = None,
) -> dict[str, Any]:
    result = await run_comic_episode_pipeline(db, episode_id, "full", options=opts)
    ep = await db.get(Episode, episode_id)
    stmt = select(Storyboard).where(Storyboard.episode_id == episode_id).order_by(Storyboard.shot_number)
    sbs = list((await db.execute(stmt)).scalars().all())
    total_dur = sum(float(s.duration or 2.5) for s in sbs)
    retention = estimate_retention_proxy(sbs, total_duration=total_dur)
    compose = result.compose or {}
    return {
        "arm": "comic",
        "episode_id": episode_id,
        "steps": result.steps,
        "video_url": compose.get("video_url"),
        "retention_proxy": retention,
        "warnings": result.warnings,
    }


async def build_ab_compare_report(
    db: AsyncSession,
    episode_id: int,
    *,
    comic_opts: Optional[ComicPipelineOptions] = None,
    video_arm: Optional[dict] = None,
    skip_comic_run: bool = False,
) -> dict[str, Any]:
    """生成对比报告；video_arm 由调用方在跑完 video 任务后填入。"""
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")
    project = await db.get(Project, ep.project_id)
    if skip_comic_run:
        stmt = select(Storyboard).where(Storyboard.episode_id == episode_id).order_by(Storyboard.shot_number)
        sbs = list((await db.execute(stmt)).scalars().all())
        total_dur = sum(float(s.duration or 2.5) for s in sbs)
        comic_arm = {
            "arm": "comic",
            "status": "skipped",
            "retention_proxy": estimate_retention_proxy(sbs, total_duration=total_dur) if sbs else {},
        }
    else:
        comic_arm = await run_comic_arm(db, episode_id, opts=comic_opts)
    report = {
        "created_at": datetime.utcnow().isoformat(sep=" "),
        "project_id": ep.project_id,
        "project_title": project.title if project else "",
        "episode_id": episode_id,
        "episode_number": ep.episode_number,
        "comic": comic_arm,
        "video": video_arm or {"arm": "video", "status": "not_run", "hint": "请从导演台 depth=full 或 video API 生成后传入 video_url 与 retention"},
        "recommendation": _recommend(comic_arm, video_arm),
    }
    path = _reports_dir() / f"ep_{episode_id}_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["report_path"] = "/storage/" + path.relative_to(STORAGE_DIR).as_posix()
    return report


def _recommend(comic: dict, video: Optional[dict]) -> str:
    c_ret = (comic.get("retention_proxy") or {}).get("retention_30s_score", 0)
    if not video or video.get("status") == "not_run":
        return f"漫剧已出片，代理 30s 留存分 {c_ret}；可再跑短剧 video 臂对比成本与观感。"
    v_ret = (video.get("retention_proxy") or {}).get("retention_30s_score", 0)
    if v_ret > c_ret + 10:
        return "短剧 video 臂代理留存更高，适合冲量；漫剧成本更低。"
    if c_ret >= v_ret:
        return "漫剧臂代理留存不输 video，建议优先漫剧日更。"
    return "两版接近，按制作成本与失败率选择。"
