"""漫剧发布 ZIP：MP4 + SRT + publish.json。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import STORAGE_DIR
from ...models.project import Episode, Project
from ...models.storyboard import Storyboard
from .publish_pack import build_comic_publish_pack
from .. import media_artifact


def _episode_export_dir(episode_id: int) -> Path:
    return STORAGE_DIR / "exports" / f"comic_episode_{episode_id}"


async def build_episode_release_zip(
    db: AsyncSession,
    episode_id: int,
    *,
    zip_path: Optional[Path] = None,
) -> Path:
    episode = await db.get(Episode, episode_id)
    if not episode:
        raise ValueError("集不存在")

    from .delivery_gate import comic_publish_block_reason

    reason = await comic_publish_block_reason(db, episode_id)
    if reason:
        raise ValueError(reason)

    export_dir = _episode_export_dir(episode_id)
    mp4 = export_dir / "episode.mp4"
    srt = export_dir / "episode.srt"

    # Batch 7 stale gate：identity-critical 镜头成片过期时拒绝打包过期发布物。
    episode_storyboards = list((await db.execute(
        select(Storyboard).where(Storyboard.episode_id == episode_id)
    )).scalars().all())
    stale_shots: list[int] = []
    for sb in episode_storyboards:
        decision = await media_artifact.evaluate_reuse(
            db,
            kind="composed_video",
            storyboard_id=sb.id,
            expected_token=sb.media_generation_token,
        )
        if decision == media_artifact.REUSE_STALE:
            stale_shots.append(sb.shot_number)
    if stale_shots:
        raise ValueError(
            f"成片产物已过期，需重新合成后再导出: 镜头 {stale_shots}"
        )

    pack = await build_comic_publish_pack(db, episode_id, use_ai=False)
    zip_path = zip_path or (export_dir / "release.zip")
    zip_path.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(mp4, arcname="episode.mp4")
        if srt.exists():
            zf.write(srt, arcname="episode.srt")
        zf.writestr(
            "publish.json",
            json.dumps(pack, ensure_ascii=False, indent=2),
        )
        cover = export_dir / "cover.jpg"
        if cover.exists():
            zf.write(cover, arcname="cover.jpg")
        hongguo = export_dir / "hongguo.json"
        if hongguo.exists():
            zf.write(hongguo, arcname="hongguo.json")
        readme = (
            f"第 {episode.episode_number} 集 · {episode.title or '未命名'}\n"
            f"推荐标题：{pack.get('recommended_title', '')}\n"
            "红果上传：episode.mp4 + cover.jpg，文案见 hongguo.json。\n"
        )
        zf.writestr("README.txt", readme.encode("utf-8"))

    return zip_path


async def build_project_release_zip(
    db: AsyncSession,
    project_id: int,
    *,
    from_episode: int = 1,
    to_episode: int = 99,
) -> Path:
    project = await db.get(Project, project_id)
    if not project:
        raise ValueError("项目不存在")

    stmt = (
        select(Episode)
        .where(Episode.project_id == project_id)
        .where(Episode.episode_number >= from_episode)
        .where(Episode.episode_number <= to_episode)
        .order_by(Episode.episode_number)
    )
    episodes = list((await db.execute(stmt)).scalars().all())
    if not episodes:
        raise ValueError("范围内无分集")

    out_dir = STORAGE_DIR / "exports" / f"comic_project_{project_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"episodes_{from_episode}_{to_episode}.zip"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        manifest: list[dict[str, Any]] = []
        for ep in episodes:
            ep_dir = _episode_export_dir(ep.id)
            mp4 = ep_dir / "episode.mp4"
            if not mp4.exists():
                continue
            prefix = f"ep_{ep.episode_number:03d}"
            zf.write(mp4, arcname=f"{prefix}/episode.mp4")
            srt = ep_dir / "episode.srt"
            if srt.exists():
                zf.write(srt, arcname=f"{prefix}/episode.srt")
            pack = await build_comic_publish_pack(db, ep.id, use_ai=False)
            zf.writestr(
                f"{prefix}/publish.json",
                json.dumps(pack, ensure_ascii=False, indent=2),
            )
            manifest.append({
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "title": ep.title,
            })
        if not manifest:
            raise ValueError("所选集数均无成片，请先合成")
        zf.writestr(
            "manifest.json",
            json.dumps(
                {"project_id": project_id, "title": project.title, "episodes": manifest},
                ensure_ascii=False,
                indent=2,
            ),
        )

    return zip_path