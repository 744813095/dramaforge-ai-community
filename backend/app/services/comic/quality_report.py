"""漫剧集制片体检报告。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ...config import STORAGE_DIR
from ...models.character import Character
from ...models.project import Episode, Project
from ...models.quality_production import ProductionJob
from ...models.task import AIConfig
from ...services.bible.scenes import load_scene_cards, scene_cards_summary
from ...services.bible.series import get_series_bible
from ...models.storyboard import Storyboard
from ...services.continuity import analyze_episode_continuity
from ..media.ffmpeg import ffmpeg_has_filter
from .delivery_score import comic_delivery_score
from .story_quality import evaluate_story_structure


def missing_image_shot_numbers(storyboards: list[Storyboard]) -> list[int]:
    """Return shots whose image cannot satisfy compose prerequisites."""
    return [
        sb.shot_number
        for sb in storyboards
        if not sb.first_frame_image or sb.status == "image_stale"
    ]


def usable_drama_clip(sb: Storyboard) -> bool:
    url = sb.video_url or ""
    motion = sb.motion or {}
    source = motion.get("clip_source_frame")
    return bool(url and sb.status != "image_stale" and not url.startswith("/storage/comic_clips/")
                and (not source or source == sb.first_frame_image))


def missing_clip_shot_numbers(storyboards: list[Storyboard]) -> list[int]:
    """Return shots whose clip cannot satisfy strict compose prerequisites."""
    return [
        sb.shot_number
        for sb in storyboards
        if not sb.video_url or sb.status == "image_stale"
    ]


async def _provider_flags(db: AsyncSession) -> dict:
    service_labels = {
        "text": "文本",
        "image": "图片",
        "tts": "TTS",
    }
    rows = await db.execute(
        select(AIConfig.service_type)
        .where(
            AIConfig.service_type.in_(tuple(service_labels)),
            AIConfig.is_default.is_(True),
        )
        .order_by(
            AIConfig.service_type,
            AIConfig.priority.desc(),
            AIConfig.id.desc(),
        )
    )
    configured = set(rows.scalars().all())
    out: dict[str, Any] = {}
    for key, label in service_labels.items():
        if key in configured:
            out[key] = {"configured": True}
        else:
            out[key] = {
                "configured": False,
                "label": f"请在 Settings 配置{label} provider",
            }
    return out


def _comic_continuity_grade(score: int) -> str:
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    return "D"


def _comic_continuity_from_storyboards(storyboards: list[Storyboard]) -> dict[str, Any]:
    """漫剧启发式连续性（不依赖 video_prompt 英文标记）。"""
    total = len(storyboards)
    if total == 0:
        return analyze_episode_continuity([])

    with_image = total - len(missing_image_shot_numbers(storyboards))
    with_chars = sum(1 for sb in storyboards if sb.characters)
    with_prompt = sum(1 for sb in storyboards if (sb.image_prompt or "").strip())
    with_dialogue = sum(1 for sb in storyboards if (sb.dialogue or "").strip())

    score = int(
        min(100, max(0,
            (with_image / total) * 35
            + (with_chars / total) * 25
            + (with_prompt / total) * 25
            + (with_dialogue / total) * 15
        ))
    )
    issues: list[str] = []
    warnings: list[str] = []
    if with_image < total:
        issues.append(f"{total - with_image} 个分镜缺少分镜图")
    if with_chars < total * 0.7:
        warnings.append(f"仅 {with_chars}/{total} 镜绑定了角色，一致风险较高")
    if with_prompt < total:
        warnings.append(f"{total - with_prompt} 镜缺少 image_prompt，建议重跑 prep")

    return {
        "score": score,
        "grade": _comic_continuity_grade(score),
        "needs_repair": score < 70 or with_image < total,
        "issues": issues,
        "warnings": warnings,
        "passed": ["分镜数据齐全"] if score >= 85 and with_image == total else [],
        "stats": {
            "total": total,
            "image_ready": with_image,
            "character_bound": with_chars,
            "prompt_coverage": round(with_prompt / total, 3),
        },
    }


async def build_comic_episode_quality(db: AsyncSession, episode_id: int) -> dict[str, Any]:
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")
    project = await db.get(Project, ep.project_id)
    bible = get_series_bible(project)
    scene_cards = await load_scene_cards(db, ep.project_id)

    stmt = (
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
        .options(selectinload(Storyboard.characters))
    )
    result = await db.execute(stmt)
    storyboards = list(result.scalars().all())
    story_report = evaluate_story_structure(storyboards)

    char_stmt = (
        select(Character)
        .where(Character.project_id == ep.project_id)
        .order_by(Character.sort_order)
    )
    char_result = await db.execute(char_stmt)
    characters = list(char_result.scalars().all())

    missing_image_shots = missing_image_shot_numbers(storyboards)
    shots_without_binding = [
        sb.shot_number for sb in storyboards if not sb.characters
    ]
    missing_portrait = [c.name for c in characters if not c.image_url]
    protagonist_missing = [
        c.name for c in characters
        if c.role_type == "protagonist" and not c.image_url
    ]

    blocking: list[str] = []
    warnings: list[str] = []

    for finding in story_report.findings:
        if finding.blocks_publish:
            blocking.append(finding.message)
        else:
            warnings.append(finding.message)

    if not storyboards:
        blocking.append("尚未拆分镜，请先执行 prep")
    if missing_image_shots:
        blocking.append(f"{len(missing_image_shots)} 个分镜缺少分镜图")
    if protagonist_missing:
        blocking.append(f"主角「{'、'.join(protagonist_missing)}」无角色立绘，跨镜一致风险高")
    elif missing_portrait:
        warnings.append(f"以下角色无立绘：{'、'.join(missing_portrait[:5])}")

    continuity = _comic_continuity_from_storyboards(storyboards)
    warnings.extend(continuity.get("warnings") or [])
    if continuity.get("needs_repair"):
        warnings.append(f"连续性评分 {continuity['score']}/100，建议检查分镜或重跑 prep")

    bible_chars = (bible.get("characters") or []) if bible else []
    if not bible or not bible_chars:
        warnings.append("未配置系列圣经，建议在 prep 前执行 bible/sync-from-characters")
    shots_with_scene_id = sum(1 for sb in storyboards if sb.scene_id)
    if storyboards and shots_with_scene_id < len(storyboards) * 0.5 and scene_cards:
        warnings.append("多数分镜未绑定场景卡 scene_id，可在项目里维护 scenes 后 prep/repair")

    export_mp4 = STORAGE_DIR / "exports" / f"comic_episode_{episode_id}" / "episode.mp4"
    has_export = export_mp4.exists() and export_mp4.stat().st_size > 0

    from .delivery_gate import comic_publish_block_reason, comic_tts_configured

    providers = await _provider_flags(db)
    say_or_cloud = await comic_tts_configured(db)
    dialogue_shots = [sb for sb in storyboards if (sb.dialogue or "").strip()]
    if dialogue_shots and not say_or_cloud:
        blocking.append("未配置 TTS，且本机 say 不可用")
    from .hongguo import assess_hongguo_speech

    for item in assess_hongguo_speech([sb.dialogue or "" for sb in storyboards]):
        warnings.append(item["detail"])
    if any(sb.qc_status == "qc_needs_human" for sb in storyboards):
        blocking.append("有镜头未通过交货门")
    publish_reason = await comic_publish_block_reason(db, episode_id, storyboards)

    ready_to_compose = bool(storyboards) and not missing_image_shots
    ready_to_publish = ready_to_compose and publish_reason is None
    if publish_reason and publish_reason not in blocking:
        blocking.append(publish_reason)

    ffmpeg_ok = True
    try:
        sub_filter = await ffmpeg_has_filter("subtitles")
    except Exception:
        sub_filter = False

    payload = {
        "episode_id": episode_id,
        "episode_status": ep.status,
        "episode_number": ep.episode_number,
        "project_id": ep.project_id,
        "ready_to_compose": ready_to_compose,
        "ready_to_publish": ready_to_publish,
        "rhythm": story_report.rhythm,
        "story_quality": story_report.model_dump(mode="json"),
        "blocking_issues": blocking,
        "warnings": warnings,
        "stats": {
            "storyboard_count": len(storyboards),
            "image_ready_count": len(storyboards) - len(missing_image_shots),
            "missing_image_shots": missing_image_shots,
            "characters_in_project": len(characters),
            "characters_with_portrait": len(characters) - len(missing_portrait),
            "characters_missing_portrait": missing_portrait,
            "shots_without_character_binding": len(shots_without_binding),
            "pending_shot_numbers": missing_image_shots,
            "has_exported_video": has_export,
        },
        "continuity": continuity,
        "bible": {
            "configured": bool(bible and bible_chars),
            "protagonist_lock": bible.get("protagonist_lock") if bible else "",
            "character_entries": len(bible_chars),
        },
        "scene_cards": {
            **scene_cards_summary(project, scene_cards),
            "shots_bound": shots_with_scene_id,
            "storyboard_count": len(storyboards),
        },
        "providers": providers,
        "tts_available_for_delivery": say_or_cloud,
        "ffmpeg": {"available": ffmpeg_ok, "subtitles_filter": sub_filter},
    }
    production_job = await db.scalar(
        select(ProductionJob)
        .where(
            ProductionJob.domain == "comic",
            ProductionJob.owner_id == "episode:%s" % episode_id,
            ProductionJob.is_current.is_(True),
        )
        .order_by(ProductionJob.created_at.desc(), ProductionJob.id.desc())
        .limit(1)
    )
    final_report = None
    if production_job is not None:
        try:
            from ..quality.repository import latest_final_report

            final_report = await latest_final_report(db, production_job.id)
        except ValueError:
            warnings.append("最终媒体实测报告无效，禁止发布")
    if final_report is not None:
        payload["production_job_id"] = production_job.id
        payload["final_media_report"] = final_report
    delivery = comic_delivery_score(payload)
    if final_report is not None:
        from ..production.publish_workflow import public_final_report_payload

        payload["final_media_report"] = public_final_report_payload(final_report)
    payload["delivery_score"] = delivery
    delivery["ready_to_publish"] = ready_to_publish and bool(delivery["ready_to_publish"])
    payload["ready_to_publish"] = delivery["ready_to_publish"]
    return payload


def portrait_status_for_characters(characters: list[Character]) -> dict:
    missing = [
        {
            "character_id": c.id,
            "name": c.name,
            "role_type": c.role_type,
        }
        for c in characters
        if not c.image_url
    ]
    return {
        "total_characters": len(characters),
        "with_portrait": len(characters) - len(missing),
        "missing": missing,
        "recommend_before_images": len(missing) > 0,
    }
