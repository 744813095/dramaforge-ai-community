"""发布检查 API"""

from __future__ import annotations

import re
import json
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import STORAGE_DIR
from ..database import get_db
from ..models.project import Episode, Project
from ..models.storyboard import Storyboard
from ..models.task import AIConfig, Task
from ..services.continuity import analyze_episode_continuity
from ..services.editorial import formal_report_matches_script

router = APIRouter(prefix="/api/release", tags=["release"])


SENSITIVE_PATTERNS = [
    "政治", "国家机关", "涉政", "邪教", "赌博", "毒品", "自杀", "血腥",
    "未成年人", "校园暴力", "歧视", "诈骗", "裸露", "色情",
]


def _storage_path(url: str | None) -> Path | None:
    if not url or not url.startswith("/storage/"):
        return None
    return STORAGE_DIR / url.removeprefix("/storage/")


def _quality_average(score: dict | None) -> float | None:
    if not score or score.get("source") != "ai_review":
        return None
    if isinstance(score.get("total_score"), (int, float)):
        value = float(score["total_score"])
        return round(value if value <= 10 else value / 10, 1)
    values = []
    for item in (score.get("scores") or {}).values():
        if isinstance(item, dict) and isinstance(item.get("score"), (int, float)):
            values.append(float(item["score"]))
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _fps_value(raw: str | None) -> float:
    if not raw:
        return 0.0
    if "/" in raw:
        numerator, denominator = raw.split("/", 1)
        try:
            return round(float(numerator) / max(float(denominator), 1.0), 2)
        except ValueError:
            return 0.0
    try:
        return round(float(raw), 2)
    except ValueError:
        return 0.0


def _probe_media(path: Path | None) -> dict:
    if not path or not path.exists():
        return {"exists": False}
    if not shutil.which("ffprobe"):
        return {"exists": True, "probe_ok": False, "warning": "缺少 ffprobe，无法校验成片规格"}

    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,width,height,r_frame_rate",
                "-show_entries",
                "format=duration,size",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"exists": True, "probe_ok": False, "warning": f"媒体探测失败: {str(exc)[:80]}"}

    if result.returncode != 0:
        return {"exists": True, "probe_ok": False, "warning": "媒体探测失败，无法读取视频规格"}

    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return {"exists": True, "probe_ok": False, "warning": "媒体探测返回异常"}

    streams = data.get("streams") or []
    video_stream = next((item for item in streams if item.get("codec_type") == "video"), {})
    has_audio = any(item.get("codec_type") == "audio" for item in streams)
    fmt = data.get("format") or {}
    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    try:
        duration = round(float(fmt.get("duration") or 0), 1)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        size_mb = round(float(fmt.get("size") or 0) / 1024 / 1024, 1)
    except (TypeError, ValueError):
        size_mb = 0.0

    return {
        "exists": True,
        "probe_ok": bool(width and height),
        "width": width,
        "height": height,
        "duration": duration,
        "fps": _fps_value(video_stream.get("r_frame_rate")),
        "has_audio": has_audio,
        "size_mb": size_mb,
    }


def _media_release_status(media: dict) -> tuple[list[str], list[str], list[str]]:
    issues: list[str] = []
    warnings: list[str] = []
    passed: list[str] = []

    if not media.get("exists"):
        issues.append("单集成片 MP4 未生成")
        return issues, warnings, passed
    if not media.get("probe_ok", True):
        warnings.append(media.get("warning") or "无法校验成片规格")
        return issues, warnings, passed

    width = int(media.get("width") or 0)
    height = int(media.get("height") or 0)
    ratio = width / height if height else 0
    duration = float(media.get("duration") or 0)
    fps = float(media.get("fps") or 0)

    if height <= width or not (0.52 <= ratio <= 0.60):
        issues.append(f"成片不是 9:16 竖屏规格: {width}x{height}")
    elif width < 720 or height < 1280:
        warnings.append(f"成片竖屏分辨率偏低: {width}x{height}")
    else:
        passed.append(f"成片规格 {width}x{height} 竖屏")

    if duration <= 0:
        issues.append("成片时长读取异常")
    elif duration < 20:
        warnings.append(f"成片时长 {duration}s，短剧发布偏短")
    elif duration > 180:
        warnings.append(f"成片时长 {duration}s，短视频发布偏长")
    else:
        passed.append(f"成片时长 {duration}s")

    if fps and fps < 24:
        warnings.append(f"帧率 {fps}fps，建议不低于 24fps")
    elif fps:
        passed.append(f"帧率 {fps}fps")

    if media.get("has_audio"):
        passed.append("成片含音轨")
    else:
        warnings.append("成片未检测到音轨，发布吸引力会下降")

    return issues, warnings, passed


def _scan_text(text: str) -> list[str]:
    hits = []
    for pattern in SENSITIVE_PATTERNS:
        if pattern in text:
            hits.append(pattern)
    return sorted(set(hits))


def _score_status(score: dict | None, script: str | None = None) -> dict:
    if score and score.get("source") != "ai_review":
        return {"ok": False, "message": "质量分来源非 AI 质检，需重新自检"}
    if not score:
        return {"ok": False, "message": "未做质量自检"}
    if not script or not formal_report_matches_script(score, script):
        return {"ok": False, "message": "正式编辑质检证据无效或已过期，需重新自检"}
    if score.get("passed") is not True or score.get("stale"):
        return {"ok": False, "message": "正式编辑质检未通过或已过期，需重新自检"}
    avg = _quality_average(score)
    if avg is None:
        return {"ok": False, "message": "未做质量自检"}
    return {
        "ok": avg >= 8,
        "message": f"平均质量分 {avg}/10",
        "average": avg,
    }


async def _check_comic_episode(episode: Episode, db: AsyncSession) -> dict:
    from ..services.comic.quality_report import build_comic_episode_quality

    quality = await build_comic_episode_quality(db, episode.id)
    issues = list(quality.get("blocking_issues") or [])
    warnings = list(quality.get("warnings") or [])
    passed: list[str] = []
    editorial = _score_status(episode.quality_score, episode.script_content)
    if editorial["ok"]:
        passed.append(editorial["message"])
    else:
        issues.append(editorial["message"])
    if quality.get("stats", {}).get("storyboard_count"):
        passed.append(f"已有 {quality['stats']['storyboard_count']} 个漫剧分镜")
    if not quality.get("stats", {}).get("missing_image_shots"):
        if quality.get("stats", {}).get("storyboard_count"):
            passed.append("分镜图齐全")
    cont = quality.get("continuity") or {}
    if cont.get("score", 0) >= 70:
        passed.append(f"连续性 {cont.get('score')}/100")
    composed_url = None
    if quality.get("stats", {}).get("has_exported_video"):
        composed_url = f"/storage/exports/comic_episode_{episode.id}/episode.mp4"
        passed.append("漫剧成片已导出")
    else:
        issues.append("漫剧成片 MP4 未生成")
    media = _probe_media(_storage_path(composed_url))
    media_issues, media_warnings, media_passed = _media_release_status(media)
    issues.extend(media_issues)
    warnings.extend(media_warnings)
    passed.extend(media_passed)
    delivery = quality.get("delivery_score") or {}
    premium_issues = []
    if delivery.get("score", 0) < 70:
        premium_issues.append(f"交付分不足: {delivery.get('score')}/100")
    return {
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "ready": not issues,
        "selected_ready": not issues and not premium_issues,
        "selected_issues": premium_issues,
        "issues": issues,
        "warnings": warnings,
        "passed": passed,
        "composed_video_url": composed_url,
        "media": media,
        "continuity": cont,
        "production_mode": "comic",
        "delivery_score": delivery,
    }


async def _check_episode(episode: Episode, db: AsyncSession) -> dict:
    project = await db.get(Project, episode.project_id)
    if project and getattr(project, "production_mode", "video") == "comic":
        return await _check_comic_episode(episode, db)

    stmt = select(Storyboard).where(Storyboard.episode_id == episode.id).order_by(Storyboard.shot_number)
    result = await db.execute(stmt)
    storyboards = result.scalars().all()

    issues = []
    warnings = []
    passed = []

    if not episode.script_content:
        issues.append("该集没有剧本")
    else:
        passed.append("剧本已生成")

    quality = _score_status(episode.quality_score, episode.script_content)
    if quality["ok"]:
        passed.append(quality["message"])
    else:
        issues.append(quality["message"])

    if not storyboards:
        issues.append("该集没有分镜")
    else:
        passed.append(f"已有 {len(storyboards)} 个分镜")
    continuity = analyze_episode_continuity(storyboards)
    if not continuity.get("needs_repair") and continuity["score"] >= 90:
        passed.extend(continuity["passed"])
    else:
        issues.extend(continuity["issues"])
        if continuity["score"] < 90 and not continuity["issues"]:
            issues.append(f"镜头连续性不足：{continuity['score']}/100")
        warnings.extend(continuity["warnings"])

    missing_videos = [sb.shot_number for sb in storyboards if not sb.video_url]
    if missing_videos:
        issues.append(f"以下镜头没有视频: {', '.join(map(str, missing_videos))}")
    elif storyboards:
        passed.append("所有分镜均有视频")

    composed_url = next((sb.composed_video_url for sb in storyboards if sb.composed_video_url), None)
    composed_path = _storage_path(composed_url)
    media = _probe_media(composed_path)
    media_issues, media_warnings, media_passed = _media_release_status(media)
    issues.extend(media_issues)
    warnings.extend(media_warnings)
    passed.extend(media_passed)

    total_duration = round(sum(float(sb.duration or 0) for sb in storyboards), 1)
    if total_duration:
        if total_duration < 20:
            warnings.append(f"预计时长 {total_duration}s，偏短")
        elif total_duration > 180:
            warnings.append(f"预计时长 {total_duration}s，偏长")
        else:
            passed.append(f"预计时长 {total_duration}s")

    subtitle_count = sum(1 for sb in storyboards if (sb.dialogue or "").strip())
    if subtitle_count:
        passed.append(f"可生成 {subtitle_count} 条字幕")
    else:
        warnings.append("分镜中没有台词字幕")

    text = "\n".join([
        episode.title or "",
        episode.outline or "",
        episode.script_content or "",
        "\n".join((sb.dialogue or "") + "\n" + (sb.description or "") for sb in storyboards),
    ])
    hits = _scan_text(text)
    if hits:
        warnings.append(f"疑似敏感词: {', '.join(hits)}")
    else:
        passed.append("未发现内置敏感词命中")

    premium_issues = []
    quality_avg = _quality_average(episode.quality_score) if quality["ok"] else None
    if quality_avg is None:
        premium_issues.append("精选级缺质量自检")
    elif quality_avg < 8:
        premium_issues.append(f"精选级质量分不足: {quality_avg}/10")
    if storyboards and continuity.get("score", 0) < 90:
        premium_issues.append(f"精选级镜头连续性不足: {continuity.get('score', 0)}/100")
    if media_issues:
        premium_issues.extend(media_issues)

    return {
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "ready": not issues,
        "selected_ready": not issues and not premium_issues,
        "selected_issues": premium_issues,
        "issues": issues,
        "warnings": warnings,
        "passed": passed,
        "composed_video_url": composed_url,
        "media": media,
        "continuity": continuity,
    }


@router.get("/episodes")
async def list_release_episodes(project_id: int, db: AsyncSession = Depends(get_db)):
    """前端成片列表接口：返回项目所有剧集（含分镜视频URL）。"""
    from ..models.storyboard import Storyboard
    stmt = (
        select(Episode, Storyboard.composed_video_url, Storyboard.video_url)
        .outerjoin(Storyboard, Storyboard.episode_id == Episode.id)
        .where(Episode.project_id == project_id)
        .order_by(Episode.episode_number)
    )
    result = await db.execute(stmt)
    rows = result.all()
    seen = set()
    episodes = []
    for ep, composed_url, video_url in rows:
        if ep.id in seen:
            continue
        seen.add(ep.id)
        final_url = composed_url or video_url or ""
        episodes.append({
            "id": ep.id,
            "episode_number": ep.episode_number,
            "title": ep.title,
            "video_url": final_url,
            "duration": 0,
            "status": ep.status,
        })
    return episodes


@router.get("/episode/{episode_id}")
async def check_episode_release(episode_id: int, db: AsyncSession = Depends(get_db)):
    episode = await db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(404, "分集不存在")
    return await _check_episode(episode, db)


@router.get("/project/{project_id}")
async def check_project_release(project_id: int, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")

    stmt = select(Episode).where(Episode.project_id == project_id).order_by(Episode.episode_number)
    result = await db.execute(stmt)
    episodes = result.scalars().all()

    checks = [await _check_episode(ep, db) for ep in episodes]
    ready_count = sum(1 for item in checks if item["ready"])
    return {
        "project_id": project.id,
        "project_title": project.title,
        "ready": ready_count == len(checks) and len(checks) > 0,
        "selected_ready": bool(checks) and all(item.get("selected_ready") for item in checks),
        "ready_count": ready_count,
        "selected_count": sum(1 for item in checks if item.get("selected_ready")),
        "total_count": len(checks),
        "episodes": checks,
    }


@router.get("/dashboard")
async def get_delivery_dashboard(db: AsyncSession = Depends(get_db)):
    """交付中控：汇总项目、成片、导出包和最近任务状态。"""
    project_result = await db.execute(select(Project).order_by(Project.updated_at.desc()))
    projects = project_result.scalars().all()
    episode_result = await db.execute(select(Episode))
    episodes = episode_result.scalars().all()
    storyboard_result = await db.execute(select(Storyboard))
    storyboards = storyboard_result.scalars().all()
    task_result = await db.execute(select(Task).order_by(Task.created_at.desc()).limit(12))
    tasks = task_result.scalars().all()
    config_result = await db.execute(select(AIConfig))
    configs = config_result.scalars().all()

    project_map = {project.id: project for project in projects}
    episode_map = {episode.id: episode for episode in episodes}
    episodes_by_project: dict[int, list[Episode]] = {}
    storyboards_by_episode: dict[int, list[Storyboard]] = {}
    for episode in episodes:
        episodes_by_project.setdefault(episode.project_id, []).append(episode)
    for storyboard in storyboards:
        storyboards_by_episode.setdefault(storyboard.episode_id, []).append(storyboard)

    sample_videos = []
    seen_urls = set()
    sorted_storyboards = sorted(
        storyboards,
        key=lambda item: item.updated_at or item.created_at,
        reverse=True,
    )
    for storyboard in sorted_storyboards:
        url = storyboard.composed_video_url
        if not url or url in seen_urls:
            continue
        path = _storage_path(url)
        if not path or not path.exists():
            continue
        episode = episode_map.get(storyboard.episode_id)
        project = project_map.get(episode.project_id) if episode else None
        media = _probe_media(path)
        _, media_warnings, media_passed = _media_release_status(media)
        release_check = await _check_episode(episode, db) if episode else None
        sample_videos.append({
            "project_id": project.id if project else None,
            "project_title": project.title if project else "未知项目",
            "episode_id": episode.id if episode else None,
            "episode_number": episode.episode_number if episode else None,
            "episode_title": episode.title if episode else "",
            "video_url": url,
            "media": media,
            "quality_average": _quality_average(episode.quality_score) if episode else None,
            "continuity_score": (release_check.get("continuity") or {}).get("score") if release_check else None,
            "release_ready": release_check.get("ready") if release_check else False,
            "selected_ready": release_check.get("selected_ready") if release_check else False,
            "selected_issues": release_check.get("selected_issues") if release_check else [],
            "warnings": media_warnings,
            "passed": media_passed,
        })
        seen_urls.add(url)
        if len(sample_videos) >= 6:
            break

    project_rows = []
    for project in projects[:10]:
        eps = episodes_by_project.get(project.id, [])
        ep_ids = {episode.id for episode in eps}
        project_storyboards = [
            storyboard
            for episode_id in ep_ids
            for storyboard in storyboards_by_episode.get(episode_id, [])
        ]
        composed_urls = {
            storyboard.composed_video_url
            for storyboard in project_storyboards
            if storyboard.composed_video_url
        }
        latest_video = next((item for item in sample_videos if item.get("project_id") == project.id), None)
        quality_values = [
            value
            for value in (_quality_average(episode.quality_score) for episode in eps)
            if value is not None
        ]
        project_rows.append({
            "id": project.id,
            "title": project.title,
            "genre": project.genre,
            "audience": project.audience,
            "status": project.status,
            "total_episodes": project.total_episodes,
            "episode_count": len(eps),
            "script_count": sum(1 for episode in eps if episode.script_content),
            "storyboard_count": len(project_storyboards),
            "composed_count": len(composed_urls),
            "quality_average": round(sum(quality_values) / len(quality_values), 1) if quality_values else None,
            "latest_video_url": latest_video.get("video_url") if latest_video else None,
            "updated_at": project.updated_at.isoformat() if project.updated_at else None,
        })

    default_services = sorted({config.service_type for config in configs if config.is_default})
    export_count = len(list((STORAGE_DIR / "exports").glob("project_*.zip")))
    composed_count = len({storyboard.composed_video_url for storyboard in storyboards if storyboard.composed_video_url})
    stale_cutoff = datetime.utcnow() - timedelta(hours=6)
    active_tasks = [
        task
        for task in tasks
        if task.status in {"pending", "processing"} and (task.started_at or task.created_at) and (task.started_at or task.created_at) >= stale_cutoff
    ]
    stale_tasks = [
        task
        for task in tasks
        if task.status in {"pending", "processing"} and (not (task.started_at or task.created_at) or (task.started_at or task.created_at) < stale_cutoff)
    ]
    selected_sample_count = sum(1 for item in sample_videos if item.get("selected_ready"))
    blocking = []
    warnings = []
    if "text" not in default_services:
        blocking.append("缺少默认文本服务，无法自动生成剧本")
    if "video" not in default_services:
        warnings.append("缺少默认视频服务，只能交付已有样片或先跑到分镜")
    if not shutil.which("ffmpeg"):
        blocking.append("缺少 FFmpeg，无法合成发布 MP4")
    if not sample_videos:
        warnings.append("还没有可预览的成片样片")
    if stale_tasks:
        warnings.append(f"{len(stale_tasks)} 个历史任务仍显示处理中，建议续跑或清理")

    if blocking:
        delivery_level = "需配置"
    elif selected_sample_count:
        delivery_level = "精选级样片"
    elif sample_videos and composed_count:
        delivery_level = "成片可交付"
    else:
        delivery_level = "可生产"

    recent_tasks = [
        {
            "id": task.id,
            "type": task.task_type,
            "name": task.task_name,
            "status": task.status,
            "progress": task.progress,
            "error": task.error_message,
            "created_at": task.created_at.isoformat() if task.created_at else None,
        }
        for task in tasks
    ]

    return {
        "delivery_level": delivery_level,
        "blocking": blocking,
        "warnings": warnings,
        "services": default_services,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "stats": {
            "project_count": len(projects),
            "episode_count": len(episodes),
            "script_count": sum(1 for episode in episodes if episode.script_content),
            "storyboard_count": len(storyboards),
            "composed_count": composed_count,
            "export_count": export_count,
            "selected_sample_count": selected_sample_count,
            "active_task_count": len(active_tasks),
            "stale_task_count": len(stale_tasks),
        },
        "projects": project_rows,
        "sample_videos": sample_videos,
        "recent_tasks": recent_tasks,
    }


@router.get("/project/{project_id}/continuity")
async def check_project_continuity(project_id: int, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")

    stmt = select(Episode).where(Episode.project_id == project_id).order_by(Episode.episode_number)
    result = await db.execute(stmt)
    episodes = result.scalars().all()
    items = []
    for ep in episodes:
        sb_result = await db.execute(
            select(Storyboard).where(Storyboard.episode_id == ep.id).order_by(Storyboard.shot_number)
        )
        continuity = analyze_episode_continuity(sb_result.scalars().all())
        items.append({
            "episode_id": ep.id,
            "episode_number": ep.episode_number,
            "title": ep.title,
            "continuity": continuity,
        })

    scores = [item["continuity"]["score"] for item in items]
    average = round(sum(scores) / len(scores), 1) if scores else 0
    return {
        "project_id": project.id,
        "project_title": project.title,
        "average": average,
        "needs_repair_count": sum(1 for item in items if item["continuity"].get("needs_repair")),
        "episodes": items,
    }


# ───────────────────────── 成片合成（前端「合成成片」按钮的后端实现） ─────────────────────────
# 背景：frontend-v2 的 ProjectDetail.vue 调 POST /api/release/compose，但后端一直没有这个路由
# → 按钮点了 404（2026-10-13 实测）。这里补上：
#   · production_mode="video"（真人短剧链路）→ 复用 video.py 的成片流程（TTS + 字幕 + BGM + 拼接）
#   · 每个可合成的集**单独建一条 video 任务**，用 GET /api/video/task/{task_id} 轮询
#   · 镜次视频缺失/产物过期 → 不硬失败，列进 skipped 让前端提示「先补哪几镜」


class ReleaseComposeRequest(BaseModel):
    project_id: int
    episode_id: Optional[int] = None       # 不传=项目内所有可合成的集
    burn_subtitles: bool = True
    include_tts: bool = True
    include_bgm: bool = True
    include_ai_watermark: bool = False


@router.post("/compose")
async def compose_project(
    req: ReleaseComposeRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """把项目里所有「镜次视频齐备」的集合成为竖屏成片（逐集建后台任务）。"""
    from ..services import media_artifact
    from .video import _init_video_task, _run_compose_episode

    project = await db.get(Project, req.project_id)
    if not project:
        raise HTTPException(404, "项目不存在")

    if (project.production_mode or "") == "comic":
        raise HTTPException(
            409,
            "该项目是漫剧(comic)模式，请用 /api/comic/episodes/{episode_id}/compose 走漫剧合成",
        )

    stmt = select(Episode).where(Episode.project_id == req.project_id).order_by(Episode.episode_number)
    episodes = list((await db.execute(stmt)).scalars().all())
    if req.episode_id is not None:
        episodes = [ep for ep in episodes if ep.id == req.episode_id]
        if not episodes:
            raise HTTPException(404, f"该集不属于项目 {req.project_id}")

    started: list[dict] = []
    skipped: list[dict] = []

    for ep in episodes:
        sb_rows = list(
            (
                await db.execute(
                    select(Storyboard)
                    .where(Storyboard.episode_id == ep.id)
                    .order_by(Storyboard.shot_number)
                )
            ).scalars().all()
        )
        if not sb_rows:
            skipped.append({"episode_id": ep.id, "episode_number": ep.episode_number, "reason": "该集没有分镜"})
            continue

        missing: list[int] = []
        for sb in sb_rows:
            if not sb.video_url:
                missing.append(sb.shot_number)
                continue
            decision = await media_artifact.evaluate_reuse(
                db,
                kind="video",
                storyboard_id=sb.id,
                expected_token=sb.media_generation_token,
            )
            if decision == media_artifact.REUSE_STALE:
                missing.append(sb.shot_number)

        if missing:
            skipped.append({
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "reason": "镜次视频缺失或产物已过期，请先重出这些镜",
                "missing_shots": missing,
                "hint": f"POST /api/video/batch {{'episode_id': {ep.id}}}",
            })
            continue

        task_id = _init_video_task(
            "compose",
            total=0,
            label=f"EP{ep.episode_number} {ep.title or ''} 成片合成",
            project_id=project.id,
            episode_id=ep.id,
        )
        background_tasks.add_task(
            _run_compose_episode,
            task_id,
            ep.id,
            req.burn_subtitles,
            req.include_tts,
            req.include_bgm,
            req.include_ai_watermark,
        )
        started.append({
            "episode_id": ep.id,
            "episode_number": ep.episode_number,
            "task_id": task_id,
            "poll": f"/api/video/task/{task_id}",
        })

    return {
        "project_id": project.id,
        "started": started,
        "skipped": skipped,
        "message": (
            f"已启动 {len(started)} 集合成"
            + (f"，{len(skipped)} 集因镜次视频缺失/过期跳过" if skipped else "")
        ),
    }
