"""视频生成 API"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Iterable, Literal, Optional
import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..config import DATA_DIR, STORAGE_DIR
from ..database import get_db, get_session_factory
from ..models.storyboard import Storyboard, storyboard_characters
from ..models.project import Episode, Project
from ..models.character import Character
from ..models.comic_production import ComicProductionRun
from ..services.comic.production_state import mark_downstream_stale, record_current_artifact
from ..services import media_artifact, video_qc
from ..services.shot_first_frame import _load_cast_embeddings
from ..ai.base import VideoTaskNotFoundError
from ..ai.manager import AIManager
from ..ai.providers.video_provider import check_video_task_throttled, video_query_id
from ..services.continuity import (
    build_continuity_video_prompt,
    flatten_reference_images,
    is_character_reference_image,
)
from ..services.motion_floor import ensure_motion_floor
from ..services.video_prompt_policy import (
    build_prioritized_video_prompt,
    ensure_distinct_prompt,
    prompt_fingerprint,
)
from ..services.comic.prompt_compiler import (
    COMIC_PROMPT_V1,
    STYLE_RETRY_LABELS,
    style_family_from_versioned_prompt,
)
from ..services.agnes_bridge import (
    AGNES_PROMPT_V1,
    build_agnes_storyboard_prompt,
    is_agnes_prompt,
)
from ..services.media.transitions import concat_with_transitions

router = APIRouter(prefix="/api/video", tags=["video"])


# ── 任务进度表 ──────────────────────────────────
_video_tasks: dict[str, dict] = {}
_storyboard_progress: dict[int, dict] = {}  # storyboard_id -> 进度详情
_video_poll_tasks: dict[int, tuple[str, asyncio.Task]] = {}


def assign_video_task_owner(
    storyboard: Storyboard,
    *,
    api_task_id: str,
    provider,
    run_id: str | None,
) -> None:
    """Persist the exact provider configuration that owns an upstream task."""
    config = getattr(provider, "config", None)
    config_id = getattr(config, "config_id", None)
    if config_id is None:
        raise ValueError("视频 Provider 缺少配置 ID，无法持久化任务归属")

    storyboard.current_video_task_id = api_task_id
    storyboard.current_video_run_id = run_id
    storyboard.current_video_config_id = config_id
    storyboard.current_video_provider = config.provider
    storyboard.current_video_model = config.model or ""


def clear_video_task_owner(storyboard: Storyboard) -> None:
    """Clear every field describing the storyboard's current upstream task."""
    storyboard.current_video_task_id = None
    storyboard.current_video_run_id = None
    storyboard.current_video_config_id = None
    storyboard.current_video_provider = None
    storyboard.current_video_model = None


def set_video_failure(
    storyboard: Storyboard,
    *,
    code: str,
    message: str,
    details: dict | list | None = None,
    candidate_url: str | None = None,
) -> None:
    """Persist a sanitized terminal reason without discarding an older candidate."""
    storyboard.video_failure_code = code[:50]
    storyboard.video_failure_message = message[:2000]
    storyboard.video_failure_details = (
        json.loads(json.dumps(details, ensure_ascii=False))
        if details is not None
        else None
    )
    if candidate_url is not None:
        storyboard.video_candidate_url = candidate_url[:500]


def clear_video_failure(
    storyboard: Storyboard,
    *,
    clear_candidate: bool,
) -> None:
    storyboard.video_failure_code = None
    storyboard.video_failure_message = None
    storyboard.video_failure_details = None
    if clear_candidate:
        storyboard.video_candidate_url = None


def serialize_video_failure(storyboard: Storyboard) -> dict | None:
    if not storyboard.video_failure_code and not storyboard.video_failure_message:
        return None
    return {
        "code": storyboard.video_failure_code or "provider_failed",
        "message": storyboard.video_failure_message or "视频生成失败",
        "details": storyboard.video_failure_details or {},
    }


def storyboard_video_status_payload(storyboard: Storyboard) -> dict:
    return {
        "storyboard_id": storyboard.id,
        "status": storyboard.status,
        "video_url": storyboard.video_url,
        "video_candidate_url": storyboard.video_candidate_url,
        "video_failure": serialize_video_failure(storyboard),
        "video_prompt": storyboard.video_prompt,
    }


async def persist_video_candidate(
    storyboard_id: int,
    api_task_id: str,
    provider_url: str,
) -> str:
    """Copy a paid provider output into stable managed storage atomically."""
    task_digest = hashlib.sha256(api_task_id.encode("utf-8")).hexdigest()[:16]
    candidate_dir = STORAGE_DIR / "videos" / "candidates"
    final_path = candidate_dir / f"storyboard_{storyboard_id}_{task_digest}.mp4"
    part_path = final_path.with_suffix(f"{final_path.suffix}.part")
    candidate_dir.mkdir(parents=True, exist_ok=True)

    if final_path.is_file() and final_path.stat().st_size > 0:
        return f"/storage/videos/candidates/{final_path.name}"

    try:
        materialized = await _materialize_clip(provider_url, part_path)
        if materialized != part_path:
            shutil.copyfile(materialized, part_path)
        if not part_path.is_file() or part_path.stat().st_size <= 0:
            raise RuntimeError("候选视频为空")
        os.replace(part_path, final_path)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise

    return f"/storage/videos/candidates/{final_path.name}"


def schedule_video_poll(storyboard_id: int, api_task_id: str, provider) -> asyncio.Task:
    """Start at most one local poll for the storyboard's current upstream task."""
    existing = _video_poll_tasks.get(storyboard_id)
    if existing:
        existing_task_id, existing_task = existing
        if existing_task_id == api_task_id and not existing_task.done():
            return existing_task
        if not existing_task.done():
            existing_task.cancel()

    task = asyncio.create_task(
        _poll_video_task(storyboard_id, api_task_id, provider)
    )
    _video_poll_tasks[storyboard_id] = (api_task_id, task)

    def remove_finished(finished: asyncio.Task) -> None:
        current = _video_poll_tasks.get(storyboard_id)
        if (
            current
            and current[0] == api_task_id
            and current[1] is finished
        ):
            _video_poll_tasks.pop(storyboard_id, None)

    task.add_done_callback(remove_finished)
    return task


async def recover_pending_video_tasks() -> dict[str, int]:
    """Resume exactly owned upstream tasks and fail unverifiable orphan rows."""
    recoverable: list[tuple[int, str, object]] = []
    failed = 0
    factory = get_session_factory()
    async with factory() as db:
        rows = (
            await db.execute(
                select(Storyboard).where(Storyboard.status == "video_pending")
            )
        ).scalars().all()

        for storyboard in rows:
            api_task_id = (storyboard.current_video_task_id or "").strip()
            snapshot_complete = (
                storyboard.current_video_config_id is not None
                and storyboard.current_video_provider is not None
                and storyboard.current_video_model is not None
            )
            if not api_task_id or not snapshot_complete:
                storyboard.status = "video_failed"
                set_video_failure(
                    storyboard,
                    code="task_not_found",
                    message="缺少可恢复的上游视频任务信息",
                )
                clear_video_task_owner(storyboard)
                failed += 1
                continue

            try:
                provider = await AIManager(db).get_video_provider(
                    storyboard.current_video_config_id
                )
            except (ValueError, RuntimeError):
                storyboard.status = "video_failed"
                set_video_failure(
                    storyboard,
                    code="task_not_found",
                    message="上游视频任务配置已失效，无法继续查询",
                )
                clear_video_task_owner(storyboard)
                failed += 1
                continue

            provider_config = provider.config
            if (
                provider_config.config_id != storyboard.current_video_config_id
                or provider_config.provider != storyboard.current_video_provider
                or (provider_config.model or "")
                != (storyboard.current_video_model or "")
            ):
                storyboard.status = "video_failed"
                set_video_failure(
                    storyboard,
                    code="task_not_found",
                    message="上游视频任务配置与提交时不一致，无法继续查询",
                )
                clear_video_task_owner(storyboard)
                failed += 1
                continue

            recoverable.append((storyboard.id, api_task_id, provider))

        await db.commit()

    for storyboard_id, api_task_id, provider in recoverable:
        schedule_video_poll(storyboard_id, api_task_id, provider)
    return {"recovered": len(recoverable), "failed": failed}


async def stop_video_poll_tasks() -> None:
    """Cancel local poll coroutines without clearing their persistent owners."""
    tasks = [entry[1] for entry in _video_poll_tasks.values()]
    _video_poll_tasks.clear()
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


TASK_STATUS_MAP = {
    "running": "processing",
    "done": "completed",
    "failed": "failed",
}

VIDEO_PROMPT_LIMIT = 1800
VERTICAL_FORMAT_DIRECTIVE = (
    "CRITICAL OUTPUT FORMAT: native vertical portrait video, true 9:16 composition, "
    "720x1280 frame, subject fills the vertical frame. Do not output landscape 16:9, "
    "do not output 896x512, do not use letterbox, black bars, side blur, split canvas "
    "or horizontal wide framing."
)


def _task_db_path() -> Path:
    return DATA_DIR / "dramaforge.db"


async def _extract_last_frame(video_url: str, work_dir: Path, shot_number: int) -> str | None:
    """从视频中提取最后一帧，返回 data URI（供下一镜头做参考图）"""
    try:
        # 先把视频下载到本地
        local_video = work_dir / f"prev_{shot_number:03}.mp4"
        if video_url.startswith("/storage/"):
            src = STORAGE_DIR / video_url.removeprefix("/storage/")
            if src.exists():
                shutil.copyfile(src, local_video)
            else:
                return None
        elif video_url.startswith("http"):
            import httpx
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
                async with client.stream("GET", video_url) as resp:
                    resp.raise_for_status()
                    with local_video.open("wb") as f:
                        async for chunk in resp.aiter_bytes():
                            f.write(chunk)
        else:
            return None

        if not local_video.exists():
            return None

        # 用 ffmpeg 提取最后一帧
        frame_path = work_dir / f"lastframe_{shot_number:03}.jpg"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y",
            "-sseof", "-0.5",  # 从倒数 0.5 秒开始
            "-i", str(local_video),
            "-frames:v", "1",
            "-q:v", "2",
            str(frame_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        if proc.returncode == 0 and frame_path.exists():
            # 转为 data URI，确保视频 API 可以接收
            import base64
            with open(frame_path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            return f"data:image/jpeg;base64,{b64}"
        return None
    except Exception:
        return None


def _character_reference_urls(characters: list[Character]) -> list[str]:
    refs: list[str] = []
    for char in characters:
        if char.image_url:
            refs.append(char.image_url)
        refs.extend(flatten_reference_images(char.reference_images))
    return refs


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        key = (url or "").split("?", 1)[0].strip()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(url)
    return result


def _storyboard_has_visual_anchor(sb: Storyboard) -> bool:
    text = " ".join(
        part
        for part in (
            sb.video_prompt or "",
            sb.image_prompt or "",
            sb.description or "",
            sb.action or "",
        )
        if part
    )
    return "Continuous visual anchor:" in text or "主角视觉锚点" in text


def _storyboard_anchor_name(sb: Storyboard) -> str:
    for char in sb.characters:
        if (char.role_type or "").strip().lower() == "protagonist":
            return char.name

    text = " ".join(
        part
        for part in (
            sb.video_prompt or "",
            sb.image_prompt or "",
            sb.description or "",
            sb.action or "",
        )
        if part
    )
    patterns = (
        r"The visual anchor actor is\s*([^;,.，。]+)",
        r"主角视觉锚点[:：]\s*([^；;，,。]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            name = match.group(1).strip()
            for token in ("始终", "留在", "在", "，", "。"):
                name = name.split(token, 1)[0].strip()
            if name:
                return name
    return ""


def _prioritized_reference_images(
    sb: Storyboard,
    previous_frame: str | None = None,
    all_characters: list[Character] | None = None,
) -> list[str]:
    """Keep visual-anchor shots focused on the protagonist instead of random supporting refs."""
    refs: list[str] = []
    if previous_frame:
        refs.append(previous_frame)

    anchor_name = _storyboard_anchor_name(sb)
    has_visual_anchor = _storyboard_has_visual_anchor(sb)
    character_pool: list[Character] = list(sb.characters)
    if all_characters:
        known_names = {char.name for char in character_pool}
        character_pool.extend(char for char in all_characters if char.name not in known_names)

    anchor_chars = [char for char in character_pool if char.name == anchor_name]
    other_chars = [char for char in sb.characters if char.name != anchor_name]

    ordered_chars = anchor_chars or []
    if not has_visual_anchor:
        protagonists = [
            char
            for char in other_chars
            if (char.role_type or "").strip().lower() == "protagonist"
        ]
        remaining = [char for char in other_chars if char not in protagonists]
        ordered_chars.extend(protagonists + remaining)

    if not ordered_chars and has_visual_anchor:
        ordered_chars = [
            char
            for char in character_pool
            if (char.role_type or "").strip().lower() == "protagonist"
        ]
    if not ordered_chars:
        ordered_chars = list(sb.characters)

    for char in ordered_chars:
        refs.extend(_character_reference_urls([char]))
    return _dedupe_urls(refs)


def _storyboard_prompt_payload(sb: Storyboard) -> dict:
    # Cast names drive the multi-character composition hint and the strict
    # person-count lock; without them a two-shot degrades to a single-actor
    # prompt at submit time. Guarded because not every caller eager-loads
    # the relationship.
    try:
        character_names = [c.name for c in (sb.characters or []) if c.name]
    except Exception:
        character_names = []
    return {
        "shot_number": sb.shot_number,
        "shot_type": getattr(sb, "shot_type", "") or "",
        "description": sb.description or "",
        "action": sb.action or "",
        "dialogue": sb.dialogue or "",
        "video_prompt": sb.video_prompt or "",
        "characters": character_names,
    }


def _with_vertical_format_directive(prompt: str) -> str:
    return build_prioritized_video_prompt(
        base_prompt=prompt,
        vertical_directive=VERTICAL_FORMAT_DIRECTIVE,
        limit=VIDEO_PROMPT_LIMIT,
    )


def motion_directive_for(base_prompt: str, *, action_hint: str = "") -> str:
    """取出该镜需要补的主体动作分句（没有就不补，返回空串）。

    只返回**增量分句**，不改 ``base_prompt`` —— 这样它才能被
    ``build_prioritized_video_prompt`` 放进 critical 段，不随 remainder 被截断。
    """
    amended = ensure_motion_floor(base_prompt, action_hint=action_hint)
    if amended == base_prompt:
        return ""
    return amended[len(base_prompt):].lstrip("；;，, ").strip()


def _build_runtime_video_prompt(sb: Storyboard, prev_sb: Storyboard | None = None) -> str:
    prompt = sb.video_prompt or ""
    if prompt.lstrip().startswith(COMIC_PROMPT_V1):
        base_prompt = prompt
    elif is_agnes_prompt(prompt):
        # Agnes 三段式（参考素材+核心创意+画面过程）已是完整编排，
        # 由 agnes_bridge 保证本体 ≤1400 字符，直接复用不重新编译。
        base_prompt = prompt
    elif (
        "This is one shot in a continuous filmed scene" in prompt
        and "Continuous visual anchor:" in prompt
        and len(prompt) <= 1800
    ):
        base_prompt = prompt
    else:
        base_prompt = build_continuity_video_prompt(
            _storyboard_prompt_payload(sb),
            prev_shot=_storyboard_prompt_payload(prev_sb) if prev_sb else None,
        )
    payload = _storyboard_prompt_payload(sb)
    motion_hint = sb.action or sb.description or ""
    return build_prioritized_video_prompt(
        base_prompt=base_prompt,
        vertical_directive=VERTICAL_FORMAT_DIRECTIVE,
        cast_names=payload["characters"],
        action=motion_hint,
        motion_directive=motion_directive_for(base_prompt, action_hint=motion_hint),
        submission_attempt=1,
        limit=VIDEO_PROMPT_LIMIT,
    )


def _build_qc_retry_prompt(
    sb: Storyboard,
    prev_sb: Storyboard | None,
    *,
    flags: Iterable[str],
    submission_attempt: int,
    prior_fingerprints: set[str],
) -> tuple[str, str]:
    payload = _storyboard_prompt_payload(sb)
    base = _build_runtime_video_prompt(sb, prev_sb)
    prompt = build_prioritized_video_prompt(
        base_prompt=base,
        vertical_directive=VERTICAL_FORMAT_DIRECTIVE,
        cast_names=payload["characters"],
        action=sb.action or sb.description or "",
        motion_directive=motion_directive_for(base, action_hint=sb.action or sb.description or ""),
        qc_flags=flags,
        submission_attempt=submission_attempt,
        limit=VIDEO_PROMPT_LIMIT,
    )
    return prompt, ensure_distinct_prompt(prompt, prior_fingerprints)


def ensure_storyboard_video_prompt(sb: Storyboard, prev_sb: Storyboard | None = None) -> str:
    """Backfill prompts for storyboards created before video prompts were persisted."""
    existing = (sb.video_prompt or "").strip()
    if existing:
        return existing
    prompt = _build_runtime_video_prompt(sb, prev_sb)
    sb.video_prompt = prompt
    return prompt


def _is_video_content_filter_error(message: str | None) -> bool:
    text = (message or "").lower()
    return any(token in text for token in ("1301", "敏感", "不安全", "contentfilter", "content filter", "unsafe"))


def _should_retry_with_safe_prompt(message: str | None) -> bool:
    text = (message or "").lower()
    return _is_video_content_filter_error(text) or "http 400" in text or "提交失败" in text


def _should_use_previous_frame(sb: Storyboard) -> bool:
    prompt = " ".join(
        part
        for part in (sb.video_prompt or "", sb.image_prompt or "", sb.description or "")
        if part
    )
    if "Scene transition continuity" in prompt:
        return False
    return True


def _build_safe_video_prompt(sb: Storyboard, prev_sb: Storyboard | None = None) -> str:
    compiled_prompt = (sb.video_prompt or "").strip()
    if compiled_prompt.startswith(COMIC_PROMPT_V1):
        style_label = STYLE_RETRY_LABELS[style_family_from_versioned_prompt(compiled_prompt)]
        return _with_vertical_format_directive(
            f"{compiled_prompt} "
            f"安全重试约束：保持原有{style_label}、主体角色和当前动作，仅表现低风险日常动作；"
            "禁止暴力、敏感内容、可读文字、水印和新增人物。"
        )
    transition = ""
    if prev_sb:
        transition = "Begin as a calm visual continuation from the previous shot, keeping the same actor, outfit, lighting and screen direction. "
    subject = "A young office employee"
    if sb.characters:
        subject = "The same office character from the previous shot"
    scene_hint = "in a bright modern office"
    if sb.description and ("会议" in sb.description or "PPT" in sb.description):
        scene_hint = "in a bright modern conference room"
    if sb.description and ("办公室" in sb.description or "电脑" in sb.description):
        scene_hint = "in a bright modern manager office"
    action = (
        f"{subject} {scene_hint} holds documents, notices a computer screen with blurred unreadable content, "
        "pauses quietly, then reacts with restrained determination."
    )
    return _with_vertical_format_directive(
        "Live-action vertical 9:16 Chinese office short drama, realistic natural acting. "
        + transition
        + action
        + " Keep wardrobe, hairstyle, props and location consistent. No readable text, no violence, no sensitive content, no poster style."
    )


def _build_portrait_retry_prompt(sb: Storyboard, prev_sb: Storyboard | None = None) -> str:
    compiled_prompt = (sb.video_prompt or "").strip()
    if compiled_prompt.startswith(COMIC_PROMPT_V1):
        style_label = STYLE_RETRY_LABELS[style_family_from_versioned_prompt(compiled_prompt)]
        return _with_vertical_format_directive(
            f"{compiled_prompt} "
            f"竖屏重试约束：生成原生 9:16 画布，主体占据竖屏主要区域，保持原有{style_label}、角色、动作和构图关系，"
            "禁止横屏裁切、信箱黑边、侧边模糊填充和分屏。"
        )
    action = " ".join(
        part
        for part in (sb.description or "", sb.action or "", sb.dialogue or "")
        if part
    )
    focused = (
        "Retry because the previous video used a horizontal canvas. Generate a fresh native portrait shot. "
        "Use a medium close-up or tight office-drama composition with Lin Xiaomei clearly visible from waist-up "
        "or chest-up, occupying the center vertical frame. Keep the same white blouse, khaki trousers, low ponytail, "
        "manager office desk, computer, files and tense door-handle suspense. "
        "Camera should feel like a real vertical phone drama clip, not a resized landscape movie. "
    )
    return _with_vertical_format_directive(f"{focused} {_build_runtime_video_prompt(sb, prev_sb)} {action}")


async def _submit_video_with_safe_fallback(
    provider,
    sb: Storyboard,
    prev_sb: Storyboard | None,
    image_url: str | None,
    reference_images: list[str] | None,
    *,
    before_submit: Callable[[], Awaitable[None]] | None = None,
) -> tuple[dict, str | None]:
    enhanced_prompt = _build_runtime_video_prompt(sb, prev_sb)
    try:
        if before_submit is not None:
            await before_submit()
        result = await provider.generate_video(
            prompt=enhanced_prompt,
            image_url=image_url,
            reference_images=reference_images[:5] if reference_images else None,
        )
        return result, None
    except Exception as exc:
        if not _should_retry_with_safe_prompt(str(exc)):
            raise

    if before_submit is not None:
        await before_submit()
    result = await provider.generate_video(
        prompt=_build_safe_video_prompt(sb, prev_sb),
        image_url=image_url,
        reference_images=reference_images[:5] if reference_images else None,
    )
    return result, "safe_prompt_submit"


async def _ensure_shot_first_frame(
    db: AsyncSession,
    sb: Storyboard,
    image_provider,
    character_reference_urls: list[str],
    force: bool = False,
    *,
    strict_canonical: bool = False,
    episode_id: int | None = None,
) -> str | None:
    # force 时强制重生成：存量首帧多为已过期的远程签名 URL，复用会让视频接口拉图失败（1210）。
    if (
        not strict_canonical
        and not force
        and sb.first_frame_image
        and not is_character_reference_image(sb.first_frame_image, character_reference_urls)
    ):
        return sb.first_frame_image
    if not image_provider or (not strict_canonical and not sb.image_prompt):
        return None

    # Canonical path: route through the first-frame facade so the confirmed-cast
    # reference images are actually sent to the provider (fixes 首帧换脸).
    # Legacy text-to-image is only allowed for shots with zero bound characters
    # (prop / empty-cast). Locked-cast shots must never silently drop references.
    from sqlalchemy import select as _select

    from ..models.character_consistency import ProviderCapabilityProfile
    from ..services import shot_first_frame
    from ..services.first_frame_qc import FirstFrameQCFailed
    from ..services.media_artifact import StoryboardNotFound
    from ..services.media_payload import CapabilityProfileRequired
    from ..services.shot_resolver import CharacterNotReady, ReferenceSetIncomplete

    profile = (
        await db.execute(
            _select(ProviderCapabilityProfile).where(
                ProviderCapabilityProfile.service_type == "image",
                ProviderCapabilityProfile.status == "verified",
            )
        )
    ).scalars().first()
    if profile is None and strict_canonical:
        raise CapabilityProfileRequired(
            "first frame requires a verified image capability profile",
            details={"reason": "no_verified_profile"},
        )

    bound_cast = list(getattr(sb, "characters", None) or [])
    has_bound_cast = len(bound_cast) > 0

    def _localize(url: str) -> str:
        if not episode_id:
            return url
        try:
            from ..services.comic.images import localize_generated_image

            return localize_generated_image(url, episode_id, sb.shot_number) or url
        except Exception:
            return url

    if profile is not None and sb.id is not None:
        try:
            result = await shot_first_frame.ensure_shot_first_frame(
                db,
                sb.id,
                image_provider=image_provider,
                profile=profile,
                force=force,
                localize=_localize,
            )
            return result.url
        except FirstFrameQCFailed:
            raise
        except (
            StoryboardNotFound,
            CharacterNotReady,
            ReferenceSetIncomplete,
            CapabilityProfileRequired,
        ):
            if strict_canonical or has_bound_cast:
                raise
            # Empty-cast / prop shot without identity system — legacy allowed.
            pass

    if strict_canonical or has_bound_cast:
        raise StoryboardNotFound(
            "canonical first frame required for locked-cast or batch path",
            details={
                "storyboard_id": sb.id,
                "bound_cast": len(bound_cast),
                "strict_canonical": strict_canonical,
            },
        )

    try:
        urls = await image_provider.generate_image(prompt=sb.image_prompt, size="768x1344", n=1)
    except Exception:
        return None
    if not urls:
        return None
    sb.first_frame_image = _localize(urls[0])
    await db.commit()
    return urls[0]


async def _has_current_canonical_first_frame(
    db: AsyncSession, sb: Storyboard
) -> bool:
    if not sb.first_frame_image or not sb.first_frame_artifact_id:
        return False
    current = await media_artifact.get_current_artifact(
        db, "first_frame", storyboard_id=sb.id
    )
    return bool(
        current is not None
        and not current.is_stale
        and current.generation_token == sb.media_generation_token
        and current.artifact_id == sb.first_frame_artifact_id
    )


async def _has_reusable_storyboard_frames(
    db: AsyncSession,
    sb: Storyboard,
    *,
    generate_last_frame: bool,
) -> bool:
    if sb.status != "image_ready":
        return False
    if not sb.first_frame_image:
        return False
    if generate_last_frame and not sb.last_frame_image:
        return False
    return await _has_current_canonical_first_frame(db, sb)


_LAST_FRAME_REFERENCE_AUTHORITY = (
    "The approved start frame is the only image reference. Preserve its exact "
    "two cast members, faces, hairstyles, wardrobe, scene composition "
    "and screen direction. Advance only the requested action. Do not add, "
    "remove, duplicate or replace any person. "
    "服装、眼镜和配饰均绑定到各自角色，禁止跨角色复制、转移或新增。"
)

_EYEWEAR_MARKERS = ("眼镜", "墨镜", "太阳镜", "护目镜", "镜框")
_NON_WEARABLE_EYEWEAR_TERMS = (
    "眼镜盒",
    "眼镜袋",
    "眼镜布",
    "眼镜套",
    "眼镜链",
    "眼镜绳",
)
_EYEWEAR_PATTERN = "(?:" + "|".join(map(re.escape, _EYEWEAR_MARKERS)) + ")"
_ABSENT_EYEWEAR_PATTERN = re.compile(
    rf"(?:(?:不|未|没有)(?:佩)?戴)(?:任何)?"
    rf"(?:(?!(?:但|而|却|佩戴|戴))[^，,、；;。\n]){{0,12}}?{_EYEWEAR_PATTERN}"
    rf"|(?:没有|无)(?:任何)?{_EYEWEAR_PATTERN}"
    rf"|{_EYEWEAR_PATTERN}(?:为|是|状态)?"
    r"(?:不佩戴|未佩戴|不戴|未戴|没有|无)"
)


def _wearable_eyewear_term(term: str) -> bool:
    normalized = re.sub(r"[\s:：=（）()【】\[\]]+", "", term)
    for non_wearable in _NON_WEARABLE_EYEWEAR_TERMS:
        normalized = normalized.replace(non_wearable, "")
    normalized = _ABSENT_EYEWEAR_PATTERN.sub("", normalized)
    return any(marker in normalized for marker in _EYEWEAR_MARKERS)


def _locked_eyewear(ref: dict) -> str:
    terms: list[str] = []
    for field in ("appearance", "costume", "hairstyle", "accessories"):
        value = str(ref.get(field) or "")
        for raw_term in re.split(r"[，,、；;。\n]+", value):
            term = " ".join(raw_term.split())
            if not term or not _wearable_eyewear_term(term):
                continue
            if term not in terms:
                terms.append(term)
    return "、".join(terms)


def _last_frame_reference_authority(refs: list[dict]) -> str:
    lines = [_LAST_FRAME_REFERENCE_AUTHORITY]
    seen_characters: set[object] = set()
    for position, ref in enumerate(refs):
        character_key = ref.get("character_id")
        if character_key is None:
            character_key = ("position", position)
        if character_key in seen_characters:
            continue
        seen_characters.add(character_key)

        name = " ".join(str(ref.get("name") or f"角色{position + 1}").split())
        eyewear = _locked_eyewear(ref)
        if eyewear:
            lines.append(
                f"角色 {name}：必须只保留锁定资料中明确列出的眼镜：{eyewear}；"
                "不得新增其他眼镜。"
            )
        else:
            lines.append(f"角色 {name}：锁定资料未列出眼镜，必须不戴任何眼镜。")
    return "\n".join(lines)


async def _localize_shot_image(url: str | None, episode_id: int, shot_number: int) -> str | None:
    if not url:
        return None
    try:
        from ..services.comic.images import localize_generated_image

        return localize_generated_image(url, episode_id, shot_number)
    except Exception:
        return url


async def _ensure_shot_last_frame(
    db: AsyncSession,
    sb: Storyboard,
    image_provider,
    *,
    episode_id: int,
    force: bool = False,
) -> str | None:
    """Generate an end keyframe using only its approved start frame as imagery."""
    if not force and sb.last_frame_image:
        return sb.last_frame_image
    if not image_provider:
        return None

    from ..models.character_consistency import ProviderCapabilityProfile
    from ..services import prompt_compiler, shot_first_frame
    from ..services.media_payload import CapabilityProfileRequired, plan_media_payload
    from ..services.shot_resolver import resolve_shot_references

    profile = (
        await db.execute(
            select(ProviderCapabilityProfile).where(
                ProviderCapabilityProfile.service_type == "image",
                ProviderCapabilityProfile.status == "verified",
            )
        )
    ).scalars().first()
    if profile is None:
        raise CapabilityProfileRequired(
            "end keyframe requires a verified image capability profile",
            details={"reason": "no_verified_profile"},
        )
    resolved = await resolve_shot_references(
        db, sb.id, sb.media_generation_token
    )
    bundle = shot_first_frame.prepare_provider_reference_bundle(
        resolved,
        profile,
        lambda value: value,
        continuity_url=sb.first_frame_image,
        require_board=False,
        continuity_only=True,
    )
    reference_authority = _last_frame_reference_authority(bundle.selected_refs)
    compiled = prompt_compiler.compile_shot_prompt(
        {
            "scene": sb.description,
            "action": sb.action,
            "shot_type": sb.shot_type,
            "camera": sb.movement,
            "frame_content": reference_authority,
        },
        bundle.selected_refs,
        None,
        "short_drama",
    )

    def _build_payload(reference_values: list[str]) -> dict:
        return {
            "prompt": compiled.prompt,
            "size": "768x1344",
            "n": 1,
            "reference_images": reference_values,
        }

    prepared = plan_media_payload(
        profile,
        prompt=compiled.prompt,
        refs=[
            {
                "value": bundle.values[0],
                "kind": "data_uri" if bundle.values[0].startswith("data:") else "url",
                "required": True,
            }
        ],
        build_payload=_build_payload,
    )

    urls = await image_provider.generate_image(**prepared.payload)
    if not urls:
        raise RuntimeError("尾帧生成未返回图片")

    localized = await _localize_shot_image(urls[0], episode_id, sb.shot_number)
    sb.last_frame_image = localized or urls[0]
    await db.commit()
    return sb.last_frame_image


def _task_progress(done: int, total: int, status: str) -> int:
    if status == "done":
        return 100
    if status == "failed":
        return 0
    if total <= 0:
        return 0
    return max(0, min(99, round(done / total * 100)))


async def _persist_task(task_id: str, task: dict) -> None:
    """异步持久化任务状态到 SQLite"""
    try:
        numeric_id = int(task_id)
    except ValueError:
        return

    now = datetime.utcnow().isoformat(sep=" ")
    status = task.get("status", "running")
    total = int(task.get("total") or 0)
    done = int(task.get("done") or 0)
    progress = _task_progress(done, total, status)
    result = task.get("result")

    async with aiosqlite.connect(_task_db_path(), timeout=30) as conn:
        await conn.execute(
            """
            UPDATE tasks
               SET status = ?,
                   progress = ?,
                   error_message = ?,
                   result = ?,
                   completed_at = CASE WHEN ? IN ('done', 'failed') THEN ? ELSE completed_at END
             WHERE id = ?
            """,
            (
                TASK_STATUS_MAP.get(status, status),
                progress,
                task.get("error"),
                json.dumps(result, ensure_ascii=False) if result is not None else None,
                status,
                now,
                numeric_id,
            ),
        )
        await conn.commit()


async def _load_persisted_task(task_id: str) -> dict | None:
    """异步从 SQLite 加载持久化的任务状态"""
    try:
        numeric_id = int(task_id)
    except ValueError:
        return None

    async with aiosqlite.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = aiosqlite.Row
        row = await conn.execute_fetchall("SELECT * FROM tasks WHERE id = ?", (numeric_id,))
    if not row:
        return None
    row = row[0]

    status_map = {"processing": "running", "completed": "done", "failed": "failed", "pending": "running"}
    result = None
    if row["result"]:
        try:
            result = json.loads(row["result"])
        except json.JSONDecodeError:
            result = None

    started = row["started_at"] or row["created_at"]
    elapsed = 0
    if started:
        try:
            elapsed = int((datetime.utcnow() - datetime.fromisoformat(started)).total_seconds())
        except ValueError:
            elapsed = 0

    return {
        "id": str(row["id"]),
        "type": row["task_type"],
        "status": status_map.get(row["status"], row["status"]),
        "total": 100,
        "done": row["progress"] or 0,
        "failed": 1 if row["status"] == "failed" else 0,
        "current": row["task_name"],
        "label": row["task_name"],
        "error": row["error_message"],
        "started_at": started,
        "elapsed_seconds": elapsed,
        "result": result,
    }


def _init_video_task(task_type: str, total: int, label: str, *, project_id: int | None = None,
                     episode_id: int | None = None, storyboard_id: int | None = None) -> str:
    """初始化视频任务（同步，因为 SQLite INSERT 很快且在请求处理中调用）"""
    now = datetime.utcnow().isoformat(sep=" ")
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (
                task_type, task_name, project_id, episode_id, storyboard_id,
                status, progress, total_steps, started_at, created_at
            ) VALUES (?, ?, ?, ?, ?, 'processing', 0, ?, ?, ?)
            """,
            (task_type, label, project_id, episode_id, storyboard_id, total, now, now),
        )
        task_id = str(cur.lastrowid)

    _video_tasks[task_id] = {
        "id": task_id,
        "type": task_type,
        "status": "running",
        "total": total,
        "done": 0,
        "failed": 0,
        "current": "",
        "label": label,
        "error": None,
        "started_at": datetime.now().isoformat(),
        "elapsed_seconds": 0,
    }
    return task_id


async def _update_video_task(task_id: str, **kwargs):
    """异步更新视频任务状态"""
    t = _video_tasks.get(task_id)
    if not t:
        return
    for k, v in kwargs.items():
        if v is not None:
            t[k] = v
    await _persist_task(task_id, t)


# ── Request Models ──

class VideoGenerateRequest(BaseModel):
    storyboard_id: int
    force: bool = False
    production_run_id: Optional[str] = None


class BatchVideoRequest(BaseModel):
    episode_id: int
    force: bool = False
    start_shot: Optional[int] = None
    end_shot: Optional[int] = None


class BatchFirstFramesRequest(BaseModel):
    """批量生成分镜首帧（及可选尾帧），作为镜头视频的硬锁图。"""
    episode_id: int
    force: bool = False
    start_shot: Optional[int] = None
    end_shot: Optional[int] = None
    generate_last_frame: bool = True


class BuildAgnesPromptRequest(BaseModel):
    """为单个分镜编译 Agnes Video 2.5 三段式提示词。"""
    storyboard_id: int
    style: str = "写实电影质感"
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"
    no_bgm: bool = True
    no_readable_text: bool = True
    persist: bool = True   # 是否覆盖写入 sb.video_prompt
    force: bool = False    # 已有 AGNES_PROMPT_V1 时是否强制重编译


class BatchAgnesPromptsRequest(BaseModel):
    """为一集所有分镜批量编译 Agnes 三段式提示词。"""
    episode_id: int
    style: str = "写实电影质感"
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"
    no_bgm: bool = True
    no_readable_text: bool = True
    persist: bool = True
    force: bool = False
    start_shot: Optional[int] = None
    end_shot: Optional[int] = None


class ComposeEpisodeRequest(BaseModel):
    episode_id: int
    burn_subtitles: bool = True
    include_tts: bool = True
    include_bgm: bool = True
    include_ai_watermark: bool = True  # AI 内容声明水印


class ExportProjectRequest(BaseModel):
    project_id: int
    start_episode: int = 1
    end_episode: Optional[int] = None


# ── 后台任务 ──

def _video_failure_message(raw, fallback: str = "unknown error") -> str:
    if isinstance(raw, dict):
        for key in ("error", "message", "msg", "task_status", "status"):
            value = raw.get(key)
            if value:
                return str(value)[:300]
    return fallback[:300]


def _clip_item_query_id(item: dict) -> str:
    """Match new Agnes video IDs while preserving historical task-ID summaries."""
    return str(item.get("api_video_id") or item.get("api_task_id") or "")


def _video_provider_identity(provider) -> tuple[str, str]:
    """Return the configured provider/model without assuming every test provider has config."""
    config = getattr(provider, "config", None)
    return (
        str(getattr(config, "provider", "") or ""),
        str(getattr(config, "model", "") or ""),
    )


def _video_task_failure_context(provider, api_task_id: str) -> dict:
    provider_name, model = _video_provider_identity(provider)
    return {
        **({"provider": provider_name} if provider_name else {}),
        **({"model": model} if model else {}),
        "api_task_id": api_task_id,
    }


FACE_QC_REASON_MESSAGES = {
    "face_drift": "人物脸部在视频中发生漂移",
    "low_face_similarity": "与锁定角色参考脸相似度较低",
    "extra_faces": "视频中出现了额外人物",
    "missing_face": "锁定角色没有出现在采样画面中",
    "unexpected_face": "视频中出现了未锁定的人脸",
    "face_count_mismatch": "视频中的人物数量与分镜角色不一致",
}


def _face_qc_reasons(flags: Iterable[str], stats: dict | None = None) -> list[str]:
    stats = stats or {}
    reasons: list[str] = []
    for flag in flags:
        key = str(flag)
        if key == "extra_faces":
            sampled = int(stats.get("sampled_frames") or 0)
            affected = int(stats.get("extra_face_frames") or 0)
            if sampled and affected:
                reasons.append(f"{sampled} 个采样帧中有 {affected} 帧出现额外人物")
                continue
        reasons.append(FACE_QC_REASON_MESSAGES.get(key, f"角色质检异常：{key}"))
    return reasons


def apply_video_result_to_clip_summary(
    summary: dict,
    *,
    storyboard_id: int,
    api_task_id: str | None = None,
    status: str,
    video_url: str | None = None,
    error: str | None = None,
) -> dict:
    updated = json.loads(json.dumps(summary or {}, ensure_ascii=False))
    items = [item for item in (updated.get("items") or []) if isinstance(item, dict)]
    for item in items:
        if item.get("storyboard_id") != storyboard_id:
            continue
        if api_task_id and _clip_item_query_id(item) != api_task_id:
            continue
        item["status"] = status
        if video_url:
            item["video_url"] = video_url
        if error:
            item["error"] = error
    updated["items"] = items
    return recount_video_clip_summary(updated)


def recount_video_clip_summary(
    summary: dict,
    *,
    expected_target_count: int | None = None,
) -> dict:
    """Recount registered and not-yet-registered AI clip targets without changing phase."""
    updated = json.loads(json.dumps(summary or {}, ensure_ascii=False))
    items = [item for item in (updated.get("items") or []) if isinstance(item, dict)]
    completed_statuses = {"succeeded", "ready"}
    failed_statuses = {"failed", "format_failed", "timeout"}
    updated["items"] = items
    updated["completed"] = sum(item.get("status") in completed_statuses for item in items)
    updated["failed"] = sum(item.get("status") in failed_statuses for item in items)
    explicit_expected = expected_target_count
    if explicit_expected is None and "expected_target_count" in updated:
        explicit_expected = int(updated.get("expected_target_count") or 0)
    total = max(
        len(items),
        int(explicit_expected if explicit_expected is not None else updated.get("total") or 0),
    )
    updated["total"] = total
    if explicit_expected is not None:
        updated["expected_target_count"] = total
    updated["pending"] = max(0, total - updated["completed"] - updated["failed"])
    return updated


async def _reconcile_clip_run_from_video_callback(
    storyboard_id: int,
    *,
    api_task_id: str | None = None,
    status: str,
    video_url: str | None = None,
    error: str | None = None,
    failure_code: str | None = None,
    failure_details: dict | None = None,
    candidate_url: str | None = None,
) -> Literal["applied", "ignored", "no_run"]:
    factory = get_session_factory()
    async with factory() as db:
        sb = await db.get(Storyboard, storyboard_id)
        if not sb:
            return "ignored"
        if not api_task_id or sb.current_video_task_id != api_task_id:
            return "ignored"
        if not sb.current_video_run_id:
            return "no_run"

        run = await db.get(ComicProductionRun, sb.current_video_run_id)
        if not run or run.episode_id != sb.episode_id or run.stage != "clips":
            return "ignored"
        if run.status in {"cancelled", "succeeded", "failed", "partial", "interrupted"}:
            return "ignored"

        summary = run.output_summary or {}
        matched_item = next((
            item
            for item in (summary.get("items") or [])
            if isinstance(item, dict)
            and item.get("storyboard_id") == storyboard_id
            and _clip_item_query_id(item) == api_task_id
        ), None)
        if not matched_item:
            return "ignored"
        updated = apply_video_result_to_clip_summary(
            summary,
            storyboard_id=storyboard_id,
            api_task_id=api_task_id,
            status=status,
            video_url=video_url,
            error=error,
        )
        run.output_summary = updated
        run.completed_count = int(updated.get("completed") or 0)
        run.failed_count = int(updated.get("failed") or 0)
        run.current_item = "AI 视频生成完成" if status == "succeeded" else "AI 视频生成失败"
        if updated.get("submissions_complete", True) and not updated.get("pending"):
            run.status = "succeeded" if not run.failed_count else ("partial" if run.completed_count else "failed")
            run.progress = 100
            run.completed_at = datetime.utcnow()
        else:
            run.status = "running"
            run.current_item = f"等待 {updated['pending']} 个 AI 视频回调"
        if error:
            run.error_code = "video_generation_failed"
            run.error_message = error[:1000]
            run.error_detail = error[:2000]
            run.error_context = {"failed_stage": "clips", "failed_storyboard_id": storyboard_id}
        elif status == "succeeded" and not run.failed_count:
            run.error_code = None
            run.error_message = None
            run.error_detail = None
            run.error_context = {}
        if status == "succeeded" and video_url:
            sb.video_url = video_url
            sb.status = "video_ready"
            clear_video_failure(sb, clear_candidate=True)
            canonical = await media_artifact.record_and_finalize_current(
                db,
                kind="video",
                generator="dramaforge:video:callback",
                generation_token=sb.media_generation_token,
                url=video_url,
                storyboard_id=sb.id,
                metadata={"api_task_id": api_task_id, "source": "clip_run_callback"},
            )
            sb.video_artifact_id = canonical.artifact_id
            await record_current_artifact(
                db,
                sb.episode_id,
                run.id,
                "clips",
                "ai_clip",
                storyboard_id=sb.id,
                shot_number=sb.shot_number,
                url=video_url,
                metadata={
                    "mode": "ai",
                    "kind": "ai_clip",
                    "api_task_id": matched_item.get("api_task_id") or api_task_id,
                    **(
                        {"api_video_id": matched_item.get("api_video_id")}
                        if matched_item.get("api_video_id")
                        else {}
                    ),
                    **(
                        {"provider": matched_item.get("provider")}
                        if matched_item.get("provider")
                        else {}
                    ),
                    **(
                        {"model": matched_item.get("model")}
                        if matched_item.get("model")
                        else {}
                    ),
                },
            )
            await mark_downstream_stale(
                db,
                sb.episode_id,
                "clips",
                shot_numbers=[sb.shot_number],
                reason="镜头视频已更新",
            )
        elif status in {"failed", "format_failed", "timeout"}:
            if status == "format_failed":
                sb.video_url = None
            sb.status = "video_failed"
            fallback_codes = {
                "format_failed": "format_failed",
                "timeout": "query_timeout",
            }
            set_video_failure(
                sb,
                code=failure_code or fallback_codes.get(status, "provider_failed"),
                message=error or "视频生成失败",
                details=failure_details,
                candidate_url=candidate_url,
            )
        clear_video_task_owner(sb)
        events = list(run.log_events or [])
        events.append({
            "at": datetime.utcnow().isoformat(),
            "level": "info" if status == "succeeded" else "error",
            "message": f"镜头 {sb.shot_number} API 视频已完成" if status == "succeeded" else f"镜头 {sb.shot_number} API 视频失败：{error or status}",
        })
        run.log_events = events[-300:]
        await db.commit()
        return "applied"


async def _apply_legacy_video_result(
    storyboard_id: int,
    *,
    api_task_id: str,
    status: str,
    video_url: str | None = None,
    error: str | None = None,
    failure_code: str | None = None,
    failure_details: dict | None = None,
    candidate_url: str | None = None,
) -> Literal["applied", "ignored"]:
    factory = get_session_factory()
    async with factory() as db:
        sb = await db.get(Storyboard, storyboard_id)
        if (
            not sb
            or sb.current_video_task_id != api_task_id
            or sb.current_video_run_id is not None
        ):
            return "ignored"
        if status == "succeeded" and video_url:
            sb.video_url = video_url
            sb.status = "video_ready"
            clear_video_failure(sb, clear_candidate=True)
            art = await media_artifact.record_and_finalize_current(
                db,
                kind="video",
                generator="dramaforge:video:legacy",
                generation_token=sb.media_generation_token,
                url=video_url,
                storyboard_id=sb.id,
                metadata={"api_task_id": api_task_id, "source": "legacy_video_result"},
            )
            sb.video_artifact_id = art.artifact_id
        else:
            if status == "format_failed":
                sb.video_url = None
            sb.status = "video_failed"
            fallback_codes = {
                "format_failed": "format_failed",
                "timeout": "query_timeout",
            }
            set_video_failure(
                sb,
                code=failure_code or fallback_codes.get(status, "provider_failed"),
                message=error or "视频生成失败",
                details=failure_details,
                candidate_url=candidate_url,
            )
        clear_video_task_owner(sb)
        await db.commit()
        return "applied"


async def _apply_polled_video_result(
    storyboard_id: int,
    api_task_id: str,
    *,
    status: str,
    video_url: str | None = None,
    error: str | None = None,
    failure_code: str | None = None,
    failure_details: dict | None = None,
    candidate_url: str | None = None,
) -> Literal["applied", "ignored", "no_run"]:
    outcome = await _reconcile_clip_run_from_video_callback(
        storyboard_id,
        api_task_id=api_task_id,
        status=status,
        video_url=video_url,
        error=error,
        failure_code=failure_code,
        failure_details=failure_details,
        candidate_url=candidate_url,
    )
    if outcome == "no_run":
        outcome = await _apply_legacy_video_result(
            storyboard_id,
            api_task_id=api_task_id,
            status=status,
            video_url=video_url,
            error=error,
            failure_code=failure_code,
            failure_details=failure_details,
            candidate_url=candidate_url,
        )
    return outcome


async def _probe_video_dimensions(path: Path) -> tuple[int, int] | None:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "json",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(stdout.decode("utf-8", errors="ignore") or "{}")
        stream = (data.get("streams") or [{}])[0]
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
    except (ValueError, TypeError, json.JSONDecodeError, IndexError):
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _is_native_portrait_dimensions(width: int, height: int) -> bool:
    if height <= width:
        return False
    ratio = width / height
    return 0.45 <= ratio <= 0.65


async def _verify_native_portrait_video(video_url: str, work_dir: Path, shot_number: int) -> dict:
    """Reject source clips that are landscape before they enter composition."""
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        local_path = await _materialize_clip(video_url, work_dir / f"probe_{shot_number:03}.mp4")
        dimensions = await _probe_video_dimensions(local_path)
    except Exception as exc:
        return {"ok": True, "warning": f"无法校验源素材比例: {str(exc)[:120]}"}

    if not dimensions:
        return {"ok": True, "warning": "无法读取源素材尺寸"}

    width, height = dimensions
    if _is_native_portrait_dimensions(width, height):
        return {"ok": True, "width": width, "height": height}
    return {
        "ok": False,
        "status": "format_failed",
        "width": width,
        "height": height,
        "error": f"源素材不是原生竖屏: {width}x{height}",
    }


async def _run_video_face_qc(storyboard_id: int, video_url: str) -> dict:
    """Sampled-frame face QC for a completed clip (clone walk-ins, identity drift).

    Only applies to shots with a bound cast. Fail-open on tooling/download
    errors so QC unavailability never blocks delivery, mirroring the
    first-frame gate's non-strict mode.
    """
    factory = get_session_factory()
    async with factory() as db:
        sb = await db.get(Storyboard, storyboard_id)
        if not sb:
            return {"ok": True, "skipped": "storyboard_missing"}
        rows = await db.execute(
            select(storyboard_characters.c.character_id).where(
                storyboard_characters.c.storyboard_id == storyboard_id
            )
        )
        character_ids = sorted({int(r[0]) for r in rows})
        if not character_ids:
            return {"ok": True, "skipped": "no_bound_cast"}
        cast_embeddings = await _load_cast_embeddings(db, character_ids)

    work_dir = STORAGE_DIR / "temp" / "face_qc" / f"storyboard_{storyboard_id}"
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        local_path = await _materialize_clip(video_url, work_dir / "source.mp4")
        result = await video_qc.evaluate_video_face_qc(
            local_path,
            expected_face_count=len(character_ids),
            cast_embeddings=cast_embeddings,
            work_dir=work_dir / "frames",
        )
    except Exception as exc:
        return {"ok": True, "warning": f"视频人脸质检不可用: {str(exc)[:120]}"}
    if result.passed:
        return {"ok": True, "details": result.details}
    return {
        "ok": False,
        "status": "face_qc_failed",
        "error": f"视频人脸质检未通过: {result.failure_summary}",
        "flags": result.flags,
        "prompt_suffix": result.rewritten_prompt_suffix,
        "details": result.details,
    }


def _face_qc_attempt_record(
    *,
    attempt: int,
    fingerprint: str,
    result: dict,
) -> dict:
    details = result.get("details") or {}
    return {
        "attempt": attempt,
        "prompt_fingerprint": fingerprint,
        "flags": [str(flag) for flag in (result.get("flags") or [])],
        "candidate_url": result.get("video_url") or None,
        "sampled_frames": details.get("sampled_frames"),
        "extra_face_frames": details.get("extra_face_frames"),
    }


def _face_qc_failure_details(result: dict) -> dict:
    details = result.get("details") or {}
    flags = [str(flag) for flag in (result.get("flags") or [])]
    payload = {
        "flags": flags,
        "reasons": _face_qc_reasons(flags, details),
        "qc": details,
    }
    if result.get("attempt_count"):
        payload["attempt_count"] = int(result["attempt_count"])
    if result.get("attempts"):
        payload["attempts"] = result["attempts"]
    return payload


async def _retry_face_qc_failures(
    *,
    provider,
    sb: Storyboard,
    prev_sb: Storyboard | None,
    image_url: str | None,
    reference_images: list[str] | None,
    work_dir: Path,
    initial_result: dict,
    initial_submission_count: int,
    initial_prompt: str,
) -> dict:
    """Run at most two adaptive, fingerprint-distinct QC repair submissions."""
    if initial_submission_count not in (1, 2, 3):
        raise ValueError("每个镜头最多允许 3 次视频提交")

    current = dict(initial_result)
    initial_fingerprint = prompt_fingerprint(initial_prompt)
    fingerprints = {initial_fingerprint}
    attempts = [
        _face_qc_attempt_record(
            attempt=initial_submission_count,
            fingerprint=initial_fingerprint,
            result=current,
        )
    ]

    for submission_attempt in range(initial_submission_count + 1, 4):
        if current.get("status") != "face_qc_failed":
            break
        retry_prompt, fingerprint = _build_qc_retry_prompt(
            sb,
            prev_sb,
            flags=current.get("flags") or [],
            submission_attempt=submission_attempt,
            prior_fingerprints=fingerprints,
        )
        fingerprints.add(fingerprint)
        retry_result = await provider.generate_video(
            prompt=retry_prompt,
            image_url=image_url,
            reference_images=reference_images[:5] if reference_images else None,
        )
        retry_query_id = video_query_id(retry_result)
        retry_video_url = retry_result.get("video_url", "")

        if retry_video_url:
            format_check = await _verify_native_portrait_video(
                retry_video_url,
                work_dir / f"face_qc_retry_{submission_attempt}",
                sb.shot_number,
            )
            if not format_check.get("ok"):
                current = {
                    "ok": False,
                    "status": "format_failed",
                    "error": format_check.get("error") or "质检重试仍不是原生竖屏",
                    "video_url": retry_video_url,
                    "details": format_check,
                }
            else:
                face_check = await _run_video_face_qc(sb.id, retry_video_url)
                if face_check.get("ok"):
                    current = {
                        "ok": True,
                        "status": "succeeded",
                        "video_url": retry_video_url,
                        "details": face_check.get("details") or {},
                    }
                else:
                    current = {
                        **face_check,
                        "ok": False,
                        "status": "face_qc_failed",
                        "video_url": retry_video_url,
                    }
        elif retry_query_id:
            factory = get_session_factory()
            async with factory() as write_db:
                fresh = await write_db.get(Storyboard, sb.id)
                if fresh:
                    fresh.video_url = None
                    fresh.status = "video_pending"
                    assign_video_task_owner(
                        fresh,
                        api_task_id=retry_query_id,
                        provider=provider,
                        run_id=None,
                    )
                    await write_db.commit()
            current = await _poll_video_task(sb.id, retry_query_id, provider)
        else:
            current = {
                "ok": False,
                "status": "failed",
                "error": "角色质检重试未返回视频地址或任务 ID",
            }

        attempts.append(
            _face_qc_attempt_record(
                attempt=submission_attempt,
                fingerprint=fingerprint,
                result=current,
            )
        )

    return {
        **current,
        "attempt_count": attempts[-1]["attempt"],
        "attempts": attempts,
    }


def _ignored_poll_result(storyboard_id: int, provider_status: str) -> dict:
    _storyboard_progress[storyboard_id].update({
        "status": "ignored",
        "message": f"忽略已取消、已结束或被较新任务替代的 {provider_status} 结果",
    })
    return {"ok": False, "status": "ignored", "provider_status": provider_status}


async def _poll_video_task(storyboard_id: int, api_task_id: str, provider, max_retries: int = 120) -> dict:
    """后台轮询单个视频任务直到完成"""
    started = datetime.now()
    elapsed = 0
    last_error = ""

    _storyboard_progress[storyboard_id] = {
        "storyboard_id": storyboard_id,
        "api_task_id": api_task_id,
        "status": "polling",
        "attempt": 0,
        "max_retries": max_retries,
        "started_at": started.isoformat(),
        "elapsed_seconds": 0,
        "message": "已提交，等待AI处理...",
    }

    attempt = 0
    rate_limit_attempts = 0
    max_rate_limit_attempts = max(3, max_retries)
    while attempt < max_retries and rate_limit_attempts < max_rate_limit_attempts:
        await asyncio.sleep(10)
        elapsed = (datetime.now() - started).total_seconds()
        display_attempt = attempt + 1

        _storyboard_progress[storyboard_id].update({
            "attempt": display_attempt,
            "elapsed_seconds": int(elapsed),
            "message": f"正在查询生成进度 (第{display_attempt}次，已等待{int(elapsed)}秒)...",
        })

        try:
            result = await check_video_task_throttled(provider, api_task_id)
            status = result.get("status", "")
            raw = result.get("raw", {})

            if status == "rate_limited":
                rate_limit_attempts += 1
                rate_message = _video_failure_message(
                    raw, "video status query rate limit exceeded"
                )
                last_error = f"视频状态查询持续限流：{rate_message}"
                retry_after = result.get("retry_after")
                wait_hint = f"，冷却至少 {retry_after} 秒" if retry_after else ""
                _storyboard_progress[storyboard_id].update({
                    "status": "polling",
                    "message": f"状态查询触发限流，正在自动退避{wait_hint}...",
                })
                continue

            attempt += 1
            if status == "succeeded":
                video_url = result.get("video_url", "")
                task_context = _video_task_failure_context(provider, api_task_id)
                if not video_url:
                    message = "上游任务完成但没有返回视频地址"
                    outcome = await _apply_polled_video_result(
                        storyboard_id,
                        api_task_id,
                        status="failed",
                        error=message,
                        failure_code="provider_missing_output",
                        failure_details=task_context,
                    )
                    if outcome == "ignored":
                        return _ignored_poll_result(storyboard_id, "succeeded")
                    _storyboard_progress[storyboard_id].update({
                        "status": "failed",
                        "message": message,
                    })
                    return {"ok": False, "status": "failed", "error": message}

                try:
                    candidate_url = await persist_video_candidate(
                        storyboard_id,
                        api_task_id,
                        str(video_url),
                    )
                except Exception:
                    message = "视频已生成，但保存本地候选失败"
                    outcome = await _apply_polled_video_result(
                        storyboard_id,
                        api_task_id,
                        status="failed",
                        error=message,
                        failure_code="candidate_persistence_failed",
                        failure_details=task_context,
                    )
                    if outcome == "ignored":
                        return _ignored_poll_result(storyboard_id, "succeeded")
                    _storyboard_progress[storyboard_id].update({
                        "status": "failed",
                        "message": message,
                    })
                    return {"ok": False, "status": "failed", "error": message}

                format_check = await _verify_native_portrait_video(
                    candidate_url,
                    STORAGE_DIR / "temp" / "format_checks" / f"storyboard_{storyboard_id}",
                    storyboard_id,
                )
                if not format_check.get("ok"):
                    message = format_check.get("error") or "源素材不是原生竖屏"
                    outcome = await _apply_polled_video_result(
                        storyboard_id,
                        api_task_id,
                        status="format_failed",
                        error=message,
                        failure_code="format_failed",
                        failure_details={
                            **task_context,
                            "width": format_check.get("width"),
                            "height": format_check.get("height"),
                        },
                        candidate_url=candidate_url,
                    )
                    if outcome == "ignored":
                        return _ignored_poll_result(storyboard_id, "succeeded")
                    _storyboard_progress[storyboard_id].update({
                        "status": "format_failed",
                        "message": message,
                    })
                    return {
                        "ok": False,
                        "status": "format_failed",
                        "error": message,
                        "video_url": candidate_url,
                        "width": format_check.get("width"),
                        "height": format_check.get("height"),
                    }

                face_qc = await _run_video_face_qc(storyboard_id, candidate_url)
                if not face_qc.get("ok"):
                    message = "角色一致性检查未通过"
                    flags = [str(flag) for flag in (face_qc.get("flags") or [])]
                    qc_details = face_qc.get("details") or {}
                    outcome = await _apply_polled_video_result(
                        storyboard_id,
                        api_task_id,
                        status="failed",
                        error=message,
                        failure_code="face_qc_failed",
                        failure_details={
                            **task_context,
                            "flags": flags,
                            "reasons": _face_qc_reasons(flags, qc_details),
                            "prompt_suffix": face_qc.get("prompt_suffix", ""),
                            "qc": qc_details,
                        },
                        candidate_url=candidate_url,
                    )
                    if outcome == "ignored":
                        return _ignored_poll_result(storyboard_id, "succeeded")
                    _storyboard_progress[storyboard_id].update({
                        "status": "face_qc_failed",
                        "message": message,
                    })
                    return {
                        "ok": False,
                        "status": "face_qc_failed",
                        "error": message,
                        "video_url": candidate_url,
                        "flags": flags,
                        "prompt_suffix": face_qc.get("prompt_suffix", ""),
                        "details": qc_details,
                    }

                outcome = await _apply_polled_video_result(
                    storyboard_id,
                    api_task_id,
                    status="succeeded",
                    video_url=candidate_url,
                )
                if outcome == "ignored":
                    return _ignored_poll_result(storyboard_id, "succeeded")
                _storyboard_progress[storyboard_id].update({
                    "status": "succeeded",
                    "video_url": candidate_url,
                    "message": f"生成完成！耗时{int(elapsed)}秒",
                })
                return {"ok": True, "status": "succeeded", "video_url": candidate_url}
            elif status == "failed":
                fail_msg = _video_failure_message(raw)
                message = "上游视频生成失败"
                outcome = await _apply_polled_video_result(
                    storyboard_id,
                    api_task_id,
                    status="failed",
                    error=message,
                    failure_code="provider_failed",
                    failure_details={
                        **_video_task_failure_context(provider, api_task_id),
                        "upstream_message": fail_msg,
                    },
                )
                if outcome == "ignored":
                    return _ignored_poll_result(storyboard_id, "failed")
                _storyboard_progress[storyboard_id].update({
                    "status": "failed",
                    "message": message,
                })
                return {"ok": False, "status": "failed", "error": fail_msg}
            else:
                _storyboard_progress[storyboard_id].update({
                    "message": f"AI正在生成视频中 (第{display_attempt}次查询，已等待{int(elapsed)}秒)...",
                })
        except VideoTaskNotFoundError:
            message = "上游视频任务不存在"
            outcome = await _apply_polled_video_result(
                storyboard_id,
                api_task_id,
                status="failed",
                error=message,
                failure_code="task_not_found",
                failure_details=_video_task_failure_context(provider, api_task_id),
            )
            if outcome == "ignored":
                return _ignored_poll_result(storyboard_id, "failed")
            _storyboard_progress[storyboard_id].update({
                "status": "failed",
                "message": message,
            })
            return {"ok": False, "status": "failed", "error": message}
        except Exception as e:
            attempt += 1
            last_error = str(e)[:300]
            _storyboard_progress[storyboard_id].update({
                "message": f"查询失败，正在重试 (第{display_attempt}次，错误: {str(e)[:60]})...",
            })

    # 超时
    _storyboard_progress[storyboard_id].update({
        "status": "timeout",
        "message": f"超时：已等待{int(elapsed)}秒，共重试{max_retries}次",
    })
    timeout_message = last_error or f"视频生成超时，已等待{int(elapsed)}秒"
    message = "视频状态查询超时"
    outcome = await _apply_polled_video_result(
        storyboard_id,
        api_task_id,
        status="timeout",
        error=message,
        failure_code="query_timeout",
        failure_details={
            **_video_task_failure_context(provider, api_task_id),
            "last_error": timeout_message,
            "attempts": attempt,
        },
    )
    if outcome == "ignored":
        return _ignored_poll_result(storyboard_id, "timeout")
    return {
        "ok": False,
        "status": "timeout",
        "error": message,
    }


async def _wait_for_existing_video_task(storyboard_id: int, max_checks: int = 120) -> dict:
    """等待当前进程里已经提交的单镜头视频任务，避免续跑时重复提交。"""
    factory = get_session_factory()
    for _ in range(max_checks):
        async with factory() as db:
            sb = await db.get(Storyboard, storyboard_id)
            if not sb:
                return {"ok": False, "status": "missing", "error": "分镜不存在"}
            if sb.video_url:
                decision = await media_artifact.evaluate_reuse(
                    db,
                    kind="video",
                    storyboard_id=sb.id,
                    expected_token=sb.media_generation_token,
                )
                if decision == media_artifact.REUSE_STALE:
                    return {
                        "ok": False,
                        "status": "stale",
                        "error": "视频产物已过期或缺少产物凭证，需重新生成",
                    }
                return {"ok": True, "status": "succeeded", "video_url": sb.video_url}
            if sb.status == "video_failed":
                return {
                    "ok": False,
                    "status": "failed",
                    "error": sb.video_failure_message or "已有视频任务生成失败",
                }

        progress = _storyboard_progress.get(storyboard_id)
        if not progress or progress.get("status") not in ("polling", "submitted"):
            return {"ok": False, "status": "stale_pending", "error": "未找到正在轮询的远端视频任务"}
        await asyncio.sleep(10)

    return {"ok": False, "status": "timeout", "error": "等待已提交视频任务超时"}


async def _run_batch_video(task_id: str, episode_id: int, force: bool = False,
                           start_shot: int | None = None, end_shot: int | None = None):
    """后台批量生成一集所有分镜的视频"""
    factory = get_session_factory()
    async with factory() as db:
        try:
            manager = AIManager(db)
            provider = await manager.get_video_provider()
        except ValueError as e:
            await _update_video_task(task_id, status="failed", error=str(e))
            return
        try:
            image_provider = await manager.get_image_provider()
        except ValueError:
            image_provider = None

        # 获取 episode 以拿到 project_id
        episode = await db.get(Episode, episode_id)
        if not episode:
            await _update_video_task(task_id, status="failed", error="集不存在")
            return

        stmt = select(Storyboard).options(selectinload(Storyboard.characters)).where(
            Storyboard.episode_id == episode_id
        ).order_by(Storyboard.shot_number)
        result = await db.execute(stmt)
        storyboards = result.scalars().all()
        await db.commit()

        if not storyboards:
            await _update_video_task(task_id, status="failed", error="该集无分镜数据")
            return

        project_characters = (
            await db.execute(select(Character).where(Character.project_id == episode.project_id))
        ).scalars().all()

        target_storyboards = [
            sb for sb in storyboards
            if (start_shot is None or sb.shot_number >= start_shot)
            and (end_shot is None or sb.shot_number <= end_shot)
        ]
        total = len(target_storyboards)
        await _update_video_task(task_id, total=total)
        failures: list[str] = []
        shot_results: list[dict] = []
        ready_count = 0
        prev_last_frame_path: str | None = None  # 上一镜头的尾帧路径
        work_dir = STORAGE_DIR / "temp" / f"batch_{task_id}"
        work_dir.mkdir(parents=True, exist_ok=True)

        for i, sb in enumerate(storyboards):
            in_target_range = (
                (start_shot is None or sb.shot_number >= start_shot)
                and (end_shot is None or sb.shot_number <= end_shot)
            )
            if not in_target_range:
                if sb.video_url:
                    prev_last_frame_path = await _extract_last_frame(sb.video_url, work_dir, sb.shot_number)
                elif sb.last_frame_image:
                    prev_last_frame_path = sb.last_frame_image
                continue

            if not sb.video_prompt:
                message = f"镜头 {sb.shot_number} 缺少视频提示词"
                failures.append(message)
                sb.status = "video_failed"
                await db.commit()
                shot_results.append({"shot_number": sb.shot_number, "status": "failed", "error": "缺少视频提示词"})
                await _update_video_task(task_id, done=ready_count, current=message)
                break

            # 跳过已有视频的分镜（但仍提取尾帧供下一镜头使用）
            if sb.video_url and not force:
                decision = await media_artifact.evaluate_reuse(
                    db,
                    kind="video",
                    storyboard_id=sb.id,
                    expected_token=sb.media_generation_token,
                )
                if decision != media_artifact.REUSE_STALE:
                    if sb.status not in ("video_ready", "composed", "done"):
                        sb.status = "video_ready"
                    await db.commit()
                    ready_count += 1
                    shot_results.append({"shot_number": sb.shot_number, "status": "skipped", "video_url": sb.video_url})
                    await _update_video_task(task_id, done=ready_count, current=f"镜头 {sb.shot_number} 已有视频，跳过")
                    # 提取尾帧供下一镜头参考
                    prev_last_frame_path = await _extract_last_frame(sb.video_url, work_dir, sb.shot_number)
                    continue
                # identity-critical 镜头缺少新鲜产物凭证：URL 非空不算成功，落到下方重新生成。
                await db.commit()

            if sb.status == "video_pending":
                await _update_video_task(task_id, current=f"等待镜头 {sb.shot_number} 已提交的视频任务...")
                wait_result = await _wait_for_existing_video_task(sb.id)
                if wait_result.get("ok") and wait_result.get("video_url"):
                    ready_count += 1
                    shot_results.append({
                        "shot_number": sb.shot_number,
                        "status": "ready",
                        "video_url": wait_result.get("video_url"),
                    })
                    await _update_video_task(task_id, done=ready_count)
                    prev_last_frame_path = await _extract_last_frame(wait_result["video_url"], work_dir, sb.shot_number)
                    continue
                if wait_result.get("status") != "stale_pending":
                    message = f"镜头 {sb.shot_number} 生成失败: {wait_result.get('error') or wait_result.get('status')}"
                    failures.append(message)
                    shot_results.append({
                        "shot_number": sb.shot_number,
                        "status": "failed",
                        "error": wait_result.get("error") or wait_result.get("status"),
                    })
                    await _update_video_task(task_id, failed=len(failures), current=message[:120])
                    break

            if force and sb.video_url:
                sb.video_url = None
                await db.commit()

            await _update_video_task(task_id, current=f"正在为镜头 {sb.shot_number} 生成视频...")

            try:
                # 优先用已锁定的分镜首帧；上一镜尾帧只作 continuity 参考，避免覆盖身份锁图。
                image_url = None
                use_previous_frame = bool(prev_last_frame_path and _should_use_previous_frame(sb))
                reference_images = _prioritized_reference_images(
                    sb,
                    prev_last_frame_path if use_previous_frame else None,
                    project_characters,
                )
                locked_first = (
                    sb.first_frame_image
                    and not is_character_reference_image(sb.first_frame_image, reference_images)
                )
                if locked_first:
                    image_url = sb.first_frame_image
                elif use_previous_frame:
                    image_url = prev_last_frame_path
                else:
                    # 视频阶段仅补缺首帧，不因 force 重生覆盖已审分镜图。
                    image_url = await _ensure_shot_first_frame(
                        db,
                        sb,
                        image_provider,
                        reference_images,
                        force=False,
                        episode_id=sb.episode_id,
                    )
                if sb.last_frame_image and sb.last_frame_image not in reference_images:
                    reference_images = _dedupe_urls([*reference_images, sb.last_frame_image])

                result, submit_repair = await _submit_video_with_safe_fallback(
                    provider,
                    sb,
                    storyboards[i - 1] if i > 0 else None,
                    image_url,
                    reference_images,
                )
                api_task_id = result.get("task_id", "")
                api_query_id = video_query_id(result)
                immediate_video_url = result.get("video_url", "")

                if immediate_video_url:
                    format_check = await _verify_native_portrait_video(
                        immediate_video_url,
                        work_dir / "format_immediate",
                        sb.shot_number,
                    )
                    if not format_check.get("ok"):
                        message = format_check.get("error") or f"镜头 {sb.shot_number} 源素材不是原生竖屏"
                        failures.append(message)
                        sb.video_url = None
                        sb.status = "video_failed"
                        await db.commit()
                        shot_results.append({
                            "shot_number": sb.shot_number,
                            "status": "failed",
                            "error": message,
                        })
                        await _update_video_task(task_id, failed=len(failures), current=message[:120])
                        break
                    immediate_face_qc = await _run_video_face_qc(sb.id, immediate_video_url)
                    if not immediate_face_qc.get("ok"):
                        await _update_video_task(
                            task_id,
                            current=f"镜头 {sb.shot_number} 角色质检未通过，正在使用不同提示词修复...",
                        )
                        initial_prompt = (
                            _build_safe_video_prompt(sb, storyboards[i - 1] if i > 0 else None)
                            if submit_repair == "safe_prompt_submit"
                            else _build_runtime_video_prompt(sb, storyboards[i - 1] if i > 0 else None)
                        )
                        retry_result = await _retry_face_qc_failures(
                            provider=provider,
                            sb=sb,
                            prev_sb=storyboards[i - 1] if i > 0 else None,
                            image_url=image_url,
                            reference_images=reference_images,
                            work_dir=work_dir,
                            initial_result={
                                **immediate_face_qc,
                                "status": "face_qc_failed",
                                "video_url": immediate_video_url,
                            },
                            initial_submission_count=2 if submit_repair else 1,
                            initial_prompt=initial_prompt,
                        )
                        if retry_result.get("ok") and retry_result.get("video_url"):
                            immediate_video_url = retry_result["video_url"]
                            submit_repair = "face_qc_retry"
                        else:
                            message = retry_result.get("error") or f"镜头 {sb.shot_number} 角色一致性检查未通过"
                            failures.append(message)
                            sb.video_url = None
                            sb.status = "video_failed"
                            set_video_failure(
                                sb,
                                code="face_qc_failed",
                                message="角色一致性检查未通过",
                                details=_face_qc_failure_details(retry_result),
                                candidate_url=retry_result.get("video_url"),
                            )
                            await db.commit()
                            shot_results.append({
                                "shot_number": sb.shot_number,
                                "status": "failed",
                                "error": message,
                            })
                            await _update_video_task(task_id, failed=len(failures), current=message[:120])
                            break
                    sb.video_url = immediate_video_url
                    sb.status = "video_ready"
                    await db.commit()
                    ready_count += 1
                    shot_results.append({
                        "shot_number": sb.shot_number,
                        "status": "ready",
                        "video_url": immediate_video_url,
                        **({"repair": submit_repair} if submit_repair else {}),
                    })
                    await _update_video_task(task_id, done=ready_count)
                    # 提取尾帧供下一镜头参考
                    prev_last_frame_path = await _extract_last_frame(immediate_video_url, work_dir, sb.shot_number)
                elif api_query_id:
                    sb.status = "video_pending"
                    assign_video_task_owner(
                        sb,
                        api_task_id=api_query_id,
                        provider=provider,
                        run_id=None,
                    )
                    await db.commit()

                    # 等待视频完成
                    poll_result = await _poll_video_task(sb.id, api_query_id, provider)
                    if poll_result.get("status") == "format_failed":
                        await _update_video_task(
                            task_id,
                            current=f"镜头 {sb.shot_number} 返回横屏源素材，正在强制原生竖屏重试...",
                        )
                        try:
                            portrait_refs = _prioritized_reference_images(sb, None, project_characters)
                            portrait_result = await provider.generate_video(
                                prompt=_build_portrait_retry_prompt(sb, storyboards[i - 1] if i > 0 else None),
                                image_url=None,
                                reference_images=portrait_refs[:5] if portrait_refs else None,
                            )
                            portrait_task_id = portrait_result.get("task_id", "")
                            portrait_query_id = video_query_id(portrait_result)
                            portrait_video_url = portrait_result.get("video_url", "")
                            api_task_id = portrait_task_id or api_task_id
                            api_query_id = portrait_query_id or api_query_id
                            submit_repair = "portrait_retry"
                            if portrait_video_url:
                                format_check = await _verify_native_portrait_video(
                                    portrait_video_url,
                                    work_dir / "format_retry",
                                    sb.shot_number,
                                )
                                if format_check.get("ok"):
                                    async with factory() as write_db:
                                        fresh = await write_db.get(Storyboard, sb.id)
                                        if fresh:
                                            fresh.video_url = portrait_video_url
                                            fresh.status = "video_ready"
                                            await write_db.commit()
                                    poll_result = {
                                        "ok": True,
                                        "status": "succeeded",
                                        "video_url": portrait_video_url,
                                    }
                                else:
                                    poll_result = {
                                        "ok": False,
                                        "status": "format_failed",
                                        "error": format_check.get("error") or "竖屏重试仍不是原生竖屏",
                                    }
                            elif portrait_query_id:
                                async with factory() as write_db:
                                    fresh = await write_db.get(Storyboard, sb.id)
                                    if fresh:
                                        fresh.video_url = None
                                        fresh.status = "video_pending"
                                        assign_video_task_owner(
                                            fresh,
                                            api_task_id=portrait_query_id,
                                            provider=provider,
                                            run_id=None,
                                        )
                                        await write_db.commit()
                                poll_result = await _poll_video_task(sb.id, portrait_query_id, provider)
                            else:
                                poll_result = {
                                    "ok": False,
                                    "status": "failed",
                                    "error": "竖屏重试未返回任务 ID",
                                }
                        except Exception as retry_exc:
                            poll_result = {
                                "ok": False,
                                "status": "failed",
                                "error": str(retry_exc)[:300],
                            }
                    if poll_result.get("status") == "face_qc_failed":
                        await _update_video_task(
                            task_id,
                            current=f"镜头 {sb.shot_number} 视频人脸质检未通过（人物分身/漂移），正在加固提示词重试...",
                        )
                        initial_submission_count = 2 if submit_repair else 1
                        if submit_repair == "safe_prompt_submit":
                            initial_prompt = _build_safe_video_prompt(
                                sb, storyboards[i - 1] if i > 0 else None
                            )
                        elif submit_repair == "portrait_retry":
                            initial_prompt = _build_portrait_retry_prompt(
                                sb, storyboards[i - 1] if i > 0 else None
                            )
                        else:
                            initial_prompt = _build_runtime_video_prompt(
                                sb, storyboards[i - 1] if i > 0 else None
                            )
                        try:
                            poll_result = await _retry_face_qc_failures(
                                provider=provider,
                                sb=sb,
                                prev_sb=storyboards[i - 1] if i > 0 else None,
                                image_url=image_url,
                                reference_images=reference_images,
                                work_dir=work_dir,
                                initial_result=poll_result,
                                initial_submission_count=initial_submission_count,
                                initial_prompt=initial_prompt,
                            )
                            submit_repair = "face_qc_retry"
                        except Exception as retry_exc:
                            poll_result = {
                                "ok": False,
                                "status": "failed",
                                "error": str(retry_exc)[:300],
                            }
                    if poll_result.get("ok") and poll_result.get("video_url"):
                        async with factory() as write_db:
                            fresh = await write_db.get(Storyboard, sb.id)
                            if fresh:
                                fresh.video_url = poll_result["video_url"]
                                fresh.status = "video_ready"
                                clear_video_failure(fresh, clear_candidate=True)
                                clear_video_task_owner(fresh)
                                await write_db.commit()
                        ready_count += 1
                        shot_results.append({
                            "shot_number": sb.shot_number,
                            "status": "ready",
                            "task_id": api_task_id,
                            "video_url": poll_result.get("video_url"),
                            **({"repair": submit_repair} if submit_repair else {}),
                        })
                        # 提取尾帧供下一镜头参考
                        prev_last_frame_path = await _extract_last_frame(poll_result["video_url"], work_dir, sb.shot_number)
                    else:
                        if _is_video_content_filter_error(poll_result.get("error")):
                            await _update_video_task(task_id, current=f"镜头 {sb.shot_number} 触发安全拦截，正在用安全提示词重试...")
                            try:
                                safe_result = await provider.generate_video(
                                    prompt=_build_safe_video_prompt(sb, storyboards[i - 1] if i > 0 else None),
                                    image_url=image_url,
                                    reference_images=reference_images[:5] if reference_images else None,
                                )
                                safe_task_id = safe_result.get("task_id", "")
                                safe_query_id = video_query_id(safe_result)
                                safe_video_url = safe_result.get("video_url", "")
                                if safe_video_url:
                                    poll_result = {"ok": True, "video_url": safe_video_url, "status": "succeeded"}
                                elif safe_query_id:
                                    sb.status = "video_pending"
                                    assign_video_task_owner(
                                        sb,
                                        api_task_id=safe_query_id,
                                        provider=provider,
                                        run_id=None,
                                    )
                                    await db.commit()
                                    poll_result = await _poll_video_task(sb.id, safe_query_id, provider)
                                    api_task_id = safe_task_id
                                    api_query_id = safe_query_id
                            except Exception as retry_exc:
                                poll_result = {"ok": False, "status": "failed", "error": str(retry_exc)[:300]}
                        if poll_result.get("ok") and poll_result.get("video_url"):
                            video_url = poll_result["video_url"]
                            async with factory() as write_db:
                                fresh = await write_db.get(Storyboard, sb.id)
                                if fresh:
                                    fresh.video_url = video_url
                                    fresh.status = "video_ready"
                                    await write_db.commit()
                            ready_count += 1
                            shot_results.append({
                                "shot_number": sb.shot_number,
                                "status": "ready",
                                "task_id": api_task_id,
                                "video_url": video_url,
                                "repair": "safe_prompt",
                            })
                            prev_last_frame_path = await _extract_last_frame(video_url, work_dir, sb.shot_number)
                            await _update_video_task(task_id, done=ready_count)
                            continue
                        if poll_result.get("status") == "face_qc_failed":
                            async with factory() as write_db:
                                fresh = await write_db.get(Storyboard, sb.id)
                                if fresh:
                                    fresh.video_url = None
                                    fresh.status = "video_failed"
                                    set_video_failure(
                                        fresh,
                                        code="face_qc_failed",
                                        message="角色一致性检查未通过",
                                        details=_face_qc_failure_details(poll_result),
                                        candidate_url=poll_result.get("video_url"),
                                    )
                                    clear_video_task_owner(fresh)
                                    await write_db.commit()
                        message = f"镜头 {sb.shot_number} 生成失败: {poll_result.get('error') or poll_result.get('status') or '未知错误'}"
                        failures.append(message)
                        shot_results.append({
                            "shot_number": sb.shot_number,
                            "status": "failed",
                            "task_id": api_task_id,
                            "error": poll_result.get("error") or poll_result.get("status"),
                        })
                        await _update_video_task(task_id, done=ready_count, failed=len(failures), current=message[:120])
                        break
                    await _update_video_task(task_id, done=ready_count)
                else:
                    sb.status = "video_failed"
                    await db.commit()
                    message = f"镜头 {sb.shot_number} 提交失败：AI 未返回任务 ID"
                    failures.append(message)
                    shot_results.append({"shot_number": sb.shot_number, "status": "failed", "error": "AI 未返回任务 ID"})
                    await _update_video_task(task_id, failed=len(failures), current=message)
                    break

            except Exception as e:
                await db.rollback()
                try:
                    fresh = await db.get(Storyboard, sb.id)
                    if fresh:
                        fresh.status = "video_failed"
                        await db.commit()
                except Exception:
                    await db.rollback()
                message = f"镜头 {sb.shot_number} 失败: {str(e)[:240]}"
                failures.append(message)
                shot_results.append({"shot_number": sb.shot_number, "status": "failed", "error": str(e)[:300]})
                await _update_video_task(task_id, failed=len(failures), current=message[:120])
                break

    task = _video_tasks.get(task_id, {})
    if task.get("status") != "failed":
        async with factory() as verify_db:
            verify_result = await verify_db.execute(
                select(Storyboard.shot_number).where(
                    Storyboard.episode_id == episode_id,
                    or_(Storyboard.video_url.is_(None), Storyboard.video_url == ""),
                ).order_by(Storyboard.shot_number)
            )
            missing = [str(num) for num in verify_result.scalars().all()]

        task_result = {
            "episode_id": episode_id,
            "total": total,
            "ready": ready_count,
            "failed": len(failures),
            "shots": shot_results,
        }
        if failures:
            task_result["errors"] = failures[:20]
        if missing:
            task_result["missing_shots"] = missing

        if failures or missing:
            parts = []
            if missing:
                parts.append(f"以下镜头还没有视频: {', '.join(missing)}")
            if failures:
                parts.append("失败原因: " + "；".join(failures[:3]))
            await _update_video_task(
                task_id,
                status="failed",
                error="；".join(parts)[:1200],
                current="视频生成未完成",
                result=task_result,
            )
        else:
            await _update_video_task(
                task_id,
                status="done",
                done=total,
                current=f"全部 {total} 个镜头视频生成完成",
                result=task_result,
            )

    # 批量生成的临时目录仅含尾帧缓存与格式校验产物（纯中间），运行结束后整体清理。
    _cleanup_work_dir(work_dir)


# ── 成片合成 ─────────────────────────────────────

def _storage_url(path: Path) -> str:
    rel = path.resolve().relative_to(STORAGE_DIR.resolve())
    return f"/storage/{rel.as_posix()}"


def _safe_name(value: str) -> str:
    value = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", value.strip())
    return value[:80] or "episode"


def _srt_timestamp(seconds: float) -> str:
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


@dataclass
class ShotTiming:
    shot_number: int
    start: float
    end: float
    caption_text: str
    video_path: Path
    audio_path: Path


def _shift_timings_for_transitions(
    timings: list[ShotTiming],
    transition_duration: float,
) -> list[ShotTiming]:
    """Shift shot/caption bounds by the visual and audio overlap between clips."""
    overlap = max(0.0, float(transition_duration))
    shifted: list[ShotTiming] = []
    cursor = 0.0
    for index, timing in enumerate(timings):
        duration = max(0.0, timing.end - timing.start)
        shifted.append(
            ShotTiming(
                shot_number=timing.shot_number,
                start=cursor,
                end=cursor + duration,
                caption_text=timing.caption_text,
                video_path=timing.video_path,
                audio_path=timing.audio_path,
            )
        )
        cursor += duration
        if index < len(timings) - 1:
            cursor -= min(overlap, max(0.0, duration - 0.01))
    return shifted


def _write_srt(timings: list["ShotTiming"], path: Path) -> None:
    lines: list[str] = []
    index = 1
    for t in timings:
        text = _caption_text(t.caption_text, max_chars=42)
        if not text:
            continue
        lines.extend([
            str(index),
            f"{_srt_timestamp(t.start)} --> {_srt_timestamp(t.end)}",
            text,
            "",
        ])
        index += 1
    path.write_text("\n".join(lines), encoding="utf-8")


_PARENTHETICAL_RE = re.compile(r"[（(][^）)]*[）)]")
_SPEAKER_PREFIX_RE = re.compile(r"^[\w·一-鿿]{1,12}[：:]\s*")
_QUOTE_CHARS = "「」『』“”‘’《》\"'"


def _strip_dialogue_noise(text: str) -> str:
    s = (text or "").strip()
    s = _PARENTHETICAL_RE.sub("", s)        # 先去舞台提示 （…）/(...)
    s = _SPEAKER_PREFIX_RE.sub("", s)       # 再去「角色名：」前缀
    s = s.translate({ord(c): None for c in _QUOTE_CHARS})  # 去引号
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _clean_spoken(text: str) -> str:
    """供 TTS 朗读：去舞台提示/说话人前缀/引号。"""
    return _strip_dialogue_noise(text)


def _clean_caption(text: str) -> str:
    """供字幕显示：当前与朗读文本同规则（去说话人前缀，短剧惯例）。"""
    return _strip_dialogue_noise(text)


def _segment_dialogue(
    raw: str, char_names: list[str], primary_name: str | None = None
) -> list[tuple[str | None, str]]:
    """把一句可能含多说话人的台词按「角色名：」切成 [(说话人, 朗读文本), ...]。

    - "小林：A  老陈：B" → [("小林","A"), ("老陈","B")]
    - 无前缀 → [(primary_name, 清洗后的整句)]
    每段文本都去掉前缀/舞台提示/引号，供 TTS 与字幕复用。
    """
    s = (raw or "").strip()
    if not s:
        return []
    names = [n for n in char_names if n]
    if names:
        pattern = re.compile(r"(" + "|".join(re.escape(n) for n in names) + r")\s*[：:]\s*")
        matches = list(pattern.finditer(s))
    else:
        matches = []
    if not matches:
        cleaned = _strip_dialogue_noise(s)
        return [(primary_name, cleaned)] if cleaned else []

    segments: list[tuple[str | None, str]] = []
    # 第一个前缀之前若有文字，归给 primary
    if matches[0].start() > 0:
        head = _strip_dialogue_noise(s[: matches[0].start()])
        if head:
            segments.append((primary_name, head))
    for i, m in enumerate(matches):
        speaker = m.group(1)
        end = matches[i + 1].start() if i + 1 < len(matches) else len(s)
        body = _strip_dialogue_noise(s[m.end():end])
        if body:
            segments.append((speaker, body))
    return segments


async def _generate_dialogue_audio(
    segments: list[tuple[str | None, str]],
    output_path: Path,
    provider,
    char_voice_id: dict[str, str],
    char_voice_style: dict[str, str],
    tmp_dir: Path,
) -> float:
    """按说话人逐段生成配音，拼接为单个音轨，返回真实时长。

    每段优先用该角色的预置音色 id（声线区分明显）；无 id 时用文字音色描述（音色设计）。
    """
    segs = [(sp, t) for sp, t in segments if t.strip()]
    if not segs:
        raise ValueError("空台词不应调用 TTS")
    # 无 provider 时退回单一音色（macOS say），不做分角色
    if provider is None:
        joined = " ".join(t for _, t in segs)
        return await _generate_tts_audio(joined, output_path, provider=None)

    seg_files: list[Path] = []
    for i, (speaker, text) in enumerate(segs):
        key = speaker or ""
        voice_id = char_voice_id.get(key) or None
        # 有预置音色就不再传描述（避免触发音色设计、并保持声线稳定）
        desc = None if voice_id else (char_voice_style.get(key) or None)
        seg_wav = tmp_dir / f"{output_path.stem}_seg{i:02}.wav"
        last_err: Exception | None = None
        for _ in range(2):
            try:
                await provider.synthesize_speech(
                    text[:800], str(seg_wav), voice=voice_id, style_prompt=desc,
                )
                if not (seg_wav.exists() and seg_wav.stat().st_size > 0):
                    raise RuntimeError("provider 返回空音频")
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                seg_wav.unlink(missing_ok=True)
        else:
            raise RuntimeError(f"分段 TTS 失败（已重试）: {last_err}")
        seg_files.append(seg_wav)

    if len(seg_files) == 1:
        await _run_command([
            "ffmpeg", "-y", "-i", str(seg_files[0]),
            "-c:a", "aac", "-b:a", "128k", str(output_path),
        ])
    else:
        args = ["ffmpeg", "-y"]
        for p in seg_files:
            args.extend(["-i", str(p)])
        n = len(seg_files)
        filt = "".join(f"[{k}:a]" for k in range(n)) + f"concat=n={n}:v=0:a=1[a]"
        args.extend(["-filter_complex", filt, "-map", "[a]",
                     "-c:a", "aac", "-b:a", "128k", str(output_path)])
        await _run_command(args)

    dur = await _probe_duration(output_path)
    if dur <= 0:
        raise RuntimeError("合成音频时长为 0")
    return dur


def _caption_text(text: str, max_chars: int = 34) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    clean = clean.replace("……", "...")
    return clean[:max_chars].strip()


def _wrap_caption(text: str, max_line_chars: int = 15) -> list[str]:
    caption = _caption_text(text)
    if not caption:
        return []
    if len(caption) <= max_line_chars:
        return [caption]
    lines = [caption[:max_line_chars], caption[max_line_chars:max_line_chars * 2]]
    tail = caption[max_line_chars * 2:]
    if tail:
        lines[-1] = lines[-1].rstrip("，。！？、,.!?") + "..."
    return [line for line in lines if line]


def _caption_font(size: int):
    from PIL import ImageFont

    candidates = [
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ]
    for font_path in candidates:
        if Path(font_path).exists():
            try:
                return ImageFont.truetype(font_path, size=size)
            except Exception:
                continue
    return ImageFont.load_default(size=size)


def _render_caption_overlay(text: str, path: Path, width: int = 720, height: int = 1280) -> bool:
    lines = _wrap_caption(text)
    if not lines:
        return False

    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    font = _caption_font(42)
    line_gap = 10
    boxes = [draw.textbbox((0, 0), line, font=font, stroke_width=4) for line in lines]
    text_heights = [box[3] - box[1] for box in boxes]
    total_height = sum(text_heights) + line_gap * (len(lines) - 1)
    y = height - 250 - total_height

    for line, box, text_height in zip(lines, boxes, text_heights):
        text_width = box[2] - box[0]
        x = (width - text_width) / 2
        draw.text(
            (x, y),
            line,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=4,
            stroke_fill=(0, 0, 0, 210),
        )
        y += text_height + line_gap

    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return True


def _hook_overlay_lines(episode: Episode) -> list[str]:
    title = _caption_text(
        episode.title or f"第{episode.episode_number}集",
        max_chars=18,
    )
    return [f"EP{episode.episode_number:02d} {title}"]


def _render_hook_overlay(episode: Episode, storyboards: list[Storyboard], path: Path,
                         width: int = 720, height: int = 1280) -> bool:

    from PIL import Image, ImageDraw

    lines = _hook_overlay_lines(episode)

    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    tag_font = _caption_font(30)
    y = 64

    tag_box = draw.textbbox((0, 0), lines[0], font=tag_font, stroke_width=2)
    tag_w = tag_box[2] - tag_box[0]
    tag_h = tag_box[3] - tag_box[1]
    tag_x = 42
    draw.rounded_rectangle(
        (tag_x - 16, y - 10, tag_x + tag_w + 16, y + tag_h + 12),
        radius=8,
        fill=(0, 0, 0, 145),
    )
    draw.text(
        (tag_x, y),
        lines[0],
        font=tag_font,
        fill=(255, 255, 255, 245),
        stroke_width=2,
        stroke_fill=(0, 0, 0, 180),
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)
    return True


async def _burn_subtitles_with_png_overlays(input_path: Path, output_path: Path,
                                            timings: list["ShotTiming"], work_dir: Path,
                                            episode: Episode | None = None,
                                            storyboards: list[Storyboard] | None = None) -> bool:
    overlays_dir = work_dir / "caption_overlays"
    overlays: list[tuple[Path, float, float]] = []
    if episode:
        hook_path = overlays_dir / "hook.png"
        if _render_hook_overlay(episode, storyboards or [], hook_path):
            overlays.append((hook_path, 0.0, 4.0))

    for index, t in enumerate(timings, start=1):
        if not t.caption_text:
            continue
        overlay_path = overlays_dir / f"caption_{index:03}.png"
        if _render_caption_overlay(t.caption_text, overlay_path):
            overlays.append((overlay_path, t.start, t.end))

    if not overlays:
        return False

    args = ["ffmpeg", "-y", "-i", str(input_path)]
    for overlay_path, _, _ in overlays:
        args.extend(["-loop", "1", "-i", str(overlay_path)])

    chains: list[str] = []
    last = "0:v"
    for input_index, (_, start, end) in enumerate(overlays, start=1):
        out = f"v{input_index}"
        chains.append(
            f"[{last}][{input_index}:v]overlay=0:0:enable='between(t,{start:.3f},{end:.3f})'[{out}]"
        )
        last = out

    args.extend([
        "-filter_complex", ";".join(chains),
        "-map", f"[{last}]",
        "-map", "0:a:0?",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        "-shortest",
        str(output_path),
    ])
    await _run_command(args)
    return True


def _ffmpeg_has_filter(name: str) -> bool:
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return f" {name} " in result.stdout


async def _run_command(args: list[str]) -> None:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        detail = (stderr or stdout).decode("utf-8", errors="ignore")[-1200:]
        raise RuntimeError(detail or f"命令执行失败: {' '.join(args)}")


async def _probe_duration(path: Path) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    if proc.returncode != 0:
        return 0.0
    try:
        return float(stdout.decode().strip())
    except ValueError:
        return 0.0


async def _materialize_clip(video_url: str, target: Path) -> Path:
    if video_url.startswith("/storage/"):
        local = STORAGE_DIR / video_url.removeprefix("/storage/")
        if local.exists():
            return local

    if video_url.startswith("http://") or video_url.startswith("https://"):
        from ..services.media.download import download_video

        return await download_video(video_url, target)

    local = Path(video_url)
    if local.exists():
        return local
    raise FileNotFoundError(f"视频不存在: {video_url}")


async def _generate_silence_audio(output_path: Path, duration: float) -> None:
    await _run_command([
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", f"{max(duration, 1.0):.2f}",
        "-c:a", "aac",
        "-b:a", "96k",
        str(output_path),
    ])


async def _generate_tts_audio(text: str, output_path: Path, provider=None) -> float:
    """生成配音并返回真实音频时长（秒）。不截断；失败重试 1 次后抛错（不静音冒充）。"""
    clean_text = re.sub(r"\s+", " ", text or "").strip()
    if not clean_text:
        raise ValueError("空台词不应调用 TTS")

    last_err: Exception | None = None
    for _ in range(2):  # 1 次 + 重试 1 次
        try:
            if provider:
                raw_path = output_path.with_suffix(".wav")
                await provider.synthesize_speech(clean_text[:800], str(raw_path))
                if not (raw_path.exists() and raw_path.stat().st_size > 0):
                    raise RuntimeError("provider 返回空音频")
                await _run_command([
                    "ffmpeg", "-y", "-i", str(raw_path),
                    "-c:a", "aac", "-b:a", "128k", str(output_path),
                ])
            else:
                if not shutil.which("say"):
                    raise RuntimeError("无 TTS provider 且系统无 say 命令")
                raw_path = output_path.with_suffix(".aiff")
                proc = await asyncio.create_subprocess_exec(
                    "say", "-v", "Tingting", "-o", str(raw_path), clean_text[:500],
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                await proc.communicate()
                if proc.returncode != 0 or not raw_path.exists():
                    raise RuntimeError("say 合成失败")
                await _run_command([
                    "ffmpeg", "-y", "-i", str(raw_path),
                    "-c:a", "aac", "-b:a", "128k", str(output_path),
                ])
            dur = await _probe_duration(output_path)
            if dur <= 0:
                raise RuntimeError("合成音频时长为 0")
            return dur
        except Exception as e:  # noqa: BLE001 - 汇总后统一抛出
            last_err = e
            output_path.unlink(missing_ok=True)
    raise RuntimeError(f"TTS 失败（已重试）: {last_err}")


async def _fit_video_to_duration(input_path: Path, output_path: Path, target_dur: float) -> None:
    """把视频调整到 target_dur：长则裁切，短则均匀重定时。仅处理视频流。"""
    src = await _probe_duration(input_path)
    common = ["-r", "30", "-an", "-c:v", "libx264",
              "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
    if src <= 0 or src >= target_dur - 0.05:
        # 量不到或够长 → 裁切到 target_dur
        await _run_command([
            "ffmpeg", "-y", "-i", str(input_path),
            "-t", f"{target_dur:.3f}", *common, str(output_path),
        ])
    else:
        stretch_ratio = target_dur / src
        if stretch_ratio > 2.0 + 1e-6:
            raise RuntimeError(
                "镜头台词过长，需要拆镜或生成更长素材"
                f"（当前需要拉伸 {stretch_ratio:.2f} 倍，最多允许 2.00 倍）"
            )
        await _run_command([
            "ffmpeg", "-y", "-i", str(input_path),
            "-vf", f"setpts={stretch_ratio:.8f}*PTS,fps=30",
            "-t", f"{target_dur:.3f}", *common, str(output_path),
        ])


async def _normalize_clip(input_path: Path, output_path: Path, audio_path: Path | None = None,
                          target_dur: float | None = None, head_pad: float = 0.0) -> None:
    video_filter = (
        "[0:v]split=2[bgsrc][fgsrc];"
        "[bgsrc]scale=720:1280:force_original_aspect_ratio=increase,"
        "crop=720:1280,boxblur=24:10,eq=saturation=0.82:brightness=-0.02[bg];"
        "[fgsrc]scale=720:1280:force_original_aspect_ratio=decrease[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]"
    )
    args = ["ffmpeg", "-y", "-i", str(input_path)]
    if audio_path:
        args.extend(["-i", str(audio_path)])
    if target_dur:
        args.extend(["-t", f"{max(target_dur, 1.0):.3f}"])
    args.extend(["-filter_complex", video_filter, "-r", "30", "-map", "[v]"])
    if audio_path:
        args.extend(["-map", "1:a:0"])
    args.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"])
    if audio_path:
        af = ""
        if head_pad and head_pad > 0:
            ms = int(round(head_pad * 1000))
            af += f"adelay={ms}|{ms},"   # 配音前留白，避免话音贴帧首
        af += "apad,loudnorm=I=-16:TP=-1.5:LRA=8,acompressor=threshold=-18dB:ratio=2.4:attack=10:release=110"
        args.extend(["-af", af, "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"])
    else:
        args.append("-an")
    args.append(str(output_path))
    await _run_command(args)


async def _mix_bgm(input_path: Path, output_path: Path) -> None:
    duration = await _probe_duration(input_path)
    if duration <= 0:
        shutil.copyfile(input_path, output_path)
        return

    await _run_command([
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-f", "lavfi",
        "-i", "sine=frequency=220:sample_rate=44100",
        "-filter_complex",
        (
            "[0:a]loudnorm=I=-16:TP=-1.5:LRA=8,"
            "acompressor=threshold=-18dB:ratio=2.4:attack=10:release=110[main];"
            "[1:a]volume=0.018[bgm];"
            "[main][bgm]amix=inputs=2:duration=first:dropout_transition=2,"
            "alimiter=limit=0.8414:level=false[a]"
        ),
        "-map", "0:v:0",
        "-map", "[a]",
        "-t", f"{duration:.2f}",
        "-c:v", "copy",
        "-c:a", "aac",
        "-b:a", "128k",
        str(output_path),
    ])


async def _finalize_delivery_audio(input_path: Path, output_path: Path) -> None:
    """Apply the delivery loudness/peak ceiling without re-encoding video."""
    await _run_command([
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-c:v", "copy",
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,alimiter=limit=0.8414:level=false",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-ac", "2",
        str(output_path),
    ])


MIN_VISUAL_DUR = 1.5   # 镜头最短视觉时长（秒）
HEAD_PAD = 0.15        # 配音前留白
TAIL_PAD = 0.35        # 配音后留白


class _ProgressCounter:
    """顺序递增的进度步数计数器。

    用 advance() 取代手算的 done=（如 len*2+1、total_steps-1），新增/删除步骤
    时不再需要同步散落各处的魔法数：只要相应增删一次 advance() 即可，total 由
    实际步数推导。advance 永不越过 total（多调用时自然封顶，不会越界）。
    """

    def __init__(self, total: int):
        self.total = total
        self.done = 0

    def advance(self, n: int = 1) -> int:
        self.done = min(self.done + n, self.total)
        return self.done


def _cleanup_work_dir(work_dir: Path, keep: Iterable[Path] = ()) -> None:
    """成功后清理临时合成产物，防止 exports/temp 跨次运行无界增长。

    keep 为最终需保留的文件（成片 mp4 与 SRT）：删除 work_dir 下其余所有中间产物
    （raw_/fit_/clip_ 切片、merged*.mp4、concat.txt、尾帧缓存等）。keep 为空时直接
    删除整个目录（如批量生成的纯尾帧缓存）。清理失败不影响主流程（仅尽力而为）。
    """
    try:
        if not work_dir.exists():
            return
        keep_resolved = {p.resolve() for p in keep}
        if not keep_resolved:
            shutil.rmtree(work_dir, ignore_errors=True)
            return
        for child in work_dir.iterdir():
            if child.resolve() in keep_resolved:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    except OSError:
        pass


async def _run_compose_episode(task_id: str, episode_id: int, burn_subtitles: bool,
                               include_tts: bool, include_bgm: bool, include_ai_watermark: bool = False):
    factory = get_session_factory()
    work_dir = STORAGE_DIR / "exports" / f"episode_{episode_id}_{task_id}"
    clips_dir = work_dir / "clips"
    audio_dir = work_dir / "audio"
    clips_dir.mkdir(parents=True, exist_ok=True)
    audio_dir.mkdir(parents=True, exist_ok=True)

    try:
        if not shutil.which("ffmpeg"):
            raise RuntimeError("未找到 ffmpeg，请先安装 ffmpeg")

        async with factory() as db:
            episode = await db.get(Episode, episode_id)
            if not episode:
                raise RuntimeError("集不存在")

            stmt = select(Storyboard).options(
                selectinload(Storyboard.characters)
            ).where(
                Storyboard.episode_id == episode_id
            ).order_by(Storyboard.shot_number)
            result = await db.execute(stmt)
            storyboards = result.scalars().all()

            if not storyboards:
                raise RuntimeError("该集还没有分镜")

            # 角色 → 音色描述映射（用于按角色分配 TTS 声线，区分男/女、年龄、气质）
            proj_chars = (await db.execute(
                select(Character).where(Character.project_id == episode.project_id)
            )).scalars().all()
            char_names = [c.name for c in proj_chars]
            # 优先用预置音色 id（不同 id = 不同声线，区分明显）；无 id 时用文字音色描述走音色设计。
            char_voice_id: dict[str, str] = {}
            char_voice_style: dict[str, str] = {}
            for c in proj_chars:
                if c.voice_id:
                    char_voice_id[c.name] = c.voice_id
                desc = "，".join(filter(None, [c.age or "", c.voice_style or ""]))
                if desc:
                    char_voice_style[c.name] = f"{desc}。竖屏短剧对白，吐字清晰自然，情绪贴合台词。"

            missing: list[str] = []
            for sb in storyboards:
                if not sb.video_url:
                    missing.append(str(sb.shot_number))
                    continue
                decision = await media_artifact.evaluate_reuse(
                    db,
                    kind="video",
                    storyboard_id=sb.id,
                    expected_token=sb.media_generation_token,
                )
                if decision == media_artifact.REUSE_STALE:
                    missing.append(str(sb.shot_number))
            await db.commit()
            if missing:
                raise RuntimeError(f"以下镜头还没有视频（或产物已过期）: {', '.join(missing)}")

            tts_provider = None
            if include_tts:
                try:
                    tts_provider = await AIManager(db).get_tts_provider()
                except ValueError:
                    tts_provider = None

            # 每镜头 2 步（配音 + 标准化）+ 字幕 + 拼接 + 可选 BGM + 封装成片。
            steps = _ProgressCounter(len(storyboards) * 2 + 3 + (1 if include_bgm else 0))
            await db.commit()
            await _update_video_task(task_id, total=steps.total, current="准备合成素材...")

            normalized_paths: list[Path] = []
            timings: list[ShotTiming] = []
            cursor = 0.0
            for idx, sb in enumerate(storyboards, start=1):
                await _update_video_task(task_id, current=f"处理镜头 {sb.shot_number}...")
                raw_path = await _materialize_clip(
                    sb.video_url,
                    clips_dir / f"raw_{sb.shot_number:03}.mp4",
                )
                primary_name = sb.characters[0].name if sb.characters else None
                segments = _segment_dialogue(sb.dialogue or "", char_names, primary_name)
                spoken = " ".join(t for _, t in segments)
                # 字幕承载去掉所有说话人前缀后的台词本体（多说话人也已合并干净）
                caption = spoken
                audio_path = audio_dir / f"shot_{sb.shot_number:03}.m4a"

                has_voice = bool(include_tts and spoken)
                if has_voice:
                    await _update_video_task(task_id, current=f"生成镜头 {sb.shot_number} 配音...")
                    audio_dur = await _generate_dialogue_audio(
                        segments, audio_path, tts_provider,
                        char_voice_id, char_voice_style, audio_dir,
                    )
                    shot_dur = max(audio_dur + HEAD_PAD + TAIL_PAD, MIN_VISUAL_DUR)
                else:
                    shot_dur = max(float(sb.duration or 3.0), MIN_VISUAL_DUR)
                    await _generate_silence_audio(audio_path, shot_dur)  # 合法静默节拍
                sb.tts_audio_url = _storage_url(audio_path)
                await _update_video_task(task_id, done=steps.advance())

                fitted_path = clips_dir / f"fit_{sb.shot_number:03}.mp4"
                await _fit_video_to_duration(raw_path, fitted_path, shot_dur)
                normalized_path = clips_dir / f"clip_{sb.shot_number:03}.mp4"
                await _update_video_task(task_id, current=f"标准化镜头 {sb.shot_number}...")
                await _normalize_clip(
                    fitted_path, normalized_path, audio_path=audio_path,
                    target_dur=shot_dur, head_pad=HEAD_PAD if has_voice else 0.0,
                )
                normalized_paths.append(normalized_path)
                timings.append(ShotTiming(
                    shot_number=sb.shot_number, start=cursor, end=cursor + shot_dur,
                    caption_text=caption,
                    video_path=normalized_path, audio_path=audio_path,
                ))
                cursor += shot_dur
                await _update_video_task(task_id, done=steps.advance())

            transition_duration = (
                0.15
                if len(normalized_paths) > 1 and _ffmpeg_has_filter("xfade")
                else 0.0
            )
            timings = _shift_timings_for_transitions(timings, transition_duration)
            srt_path = work_dir / "subtitles.srt"
            _write_srt(timings, srt_path)
            await _update_video_task(task_id, done=steps.advance(), current="生成字幕文件...")

            merged_path = work_dir / "merged.mp4"
            await _update_video_task(task_id, current="拼接镜头...")
            await concat_with_transitions(
                normalized_paths,
                merged_path,
                transition_durations=[transition_duration] * (len(normalized_paths) - 1),
                transition_names=["fadeblack"] * (len(normalized_paths) - 1),
                default_transition="fadeblack",
                audio_mode="crossfade",
            )
            await _update_video_task(task_id, done=steps.advance())

            mixed_path = merged_path
            if include_bgm:
                mixed_path = work_dir / "merged_with_bgm.mp4"
                await _update_video_task(task_id, current="混合背景音乐...")
                await _mix_bgm(merged_path, mixed_path)
                await _update_video_task(task_id, done=steps.advance())

            output_name = _safe_name(episode.title or f"episode_{episode.episode_number}")
            output_path = work_dir / f"{output_name}.mp4"
            can_burn_subtitles = (
                burn_subtitles
                and srt_path.read_text(encoding="utf-8").strip()
                and _ffmpeg_has_filter("subtitles")
            )
            if can_burn_subtitles:
                await _update_video_task(task_id, current="烧录字幕...")
                subtitle_filter = (
                    f"subtitles=filename='{srt_path.as_posix()}':"
                    "force_style='Fontsize=34,PrimaryColour=&H00FFFFFF&,"
                    "OutlineColour=&HCC000000&,BorderStyle=1,Outline=3,"
                    "Shadow=1,Alignment=2,MarginV=150'"
                )
                await _run_command([
                    "ffmpeg", "-y",
                    "-i", str(mixed_path),
                    "-vf", subtitle_filter,
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "23",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    str(output_path),
                ])
            else:
                burned_with_png = False
                if burn_subtitles and srt_path.read_text(encoding="utf-8").strip():
                    await _update_video_task(task_id, current="使用图片字幕兜底烧录...")
                    try:
                        burned_with_png = await _burn_subtitles_with_png_overlays(
                            mixed_path, output_path, timings, work_dir, episode, storyboards,
                        )
                    except Exception:
                        burned_with_png = False
                if not burned_with_png:
                    output_path = work_dir / f"{output_name}_no_subtitles.mp4"
                    shutil.copyfile(mixed_path, output_path)
                    if burn_subtitles:
                        await _update_video_task(task_id, current="当前 ffmpeg 不支持字幕烧录，已导出外挂 SRT 字幕")
            await _update_video_task(task_id, done=steps.advance(), current="封装成片...")

            # AI 水印/声明
            if include_ai_watermark:
                await _update_video_task(task_id, current="添加 AI 声明水印...")
                watermark_path = work_dir / f"{output_name}_watermarked.mp4"
                watermark_filter = (
                    "drawtext=text='AI 生成内容':"
                    "fontcolor=white@0.6:fontsize=16:"
                    "x=w-tw-12:y=h-th-12:"
                    "shadowcolor=black@0.4:shadowx=1:shadowy=1"
                )
                try:
                    await _run_command([
                        "ffmpeg", "-y",
                        "-i", str(output_path),
                        "-vf", watermark_filter,
                        "-c:v", "libx264",
                        "-preset", "veryfast",
                        "-crf", "23",
                        "-pix_fmt", "yuv420p",
                        "-c:a", "copy",
                        str(watermark_path),
                    ])
                    output_path = watermark_path
                except Exception:
                    pass  # 水印失败不影响主流程

            await _update_video_task(task_id, current="标准化成片响度与峰值...")
            delivery_path = work_dir / f"{output_name}_delivery.mp4"
            await _finalize_delivery_audio(output_path, delivery_path)
            canonical_output_path = work_dir / f"{output_name}.mp4"
            os.replace(delivery_path, canonical_output_path)
            if output_path != canonical_output_path:
                output_path.unlink(missing_ok=True)
            output_path = canonical_output_path

            output_url = _storage_url(output_path)
            srt_url = _storage_url(srt_path)
            for sb in storyboards:
                sb.composed_video_url = output_url
                sb.status = "composed"
            await db.commit()

        # 成功后清理中间产物（切片/拼接临时文件），仅保留最终成片与 SRT。
        _cleanup_work_dir(work_dir, keep=(output_path, srt_path))

        await _update_video_task(
            task_id,
            status="done",
            done=steps.total,
            current="成片合成完成",
            result={"video_url": output_url, "srt_url": srt_url},
        )
    except Exception as e:
        await _update_video_task(task_id, status="failed", error=str(e)[:1200], current="合成失败")


async def _run_export_project(task_id: str, project_id: int, start_episode: int, end_episode: int | None):
    factory = get_session_factory()
    work_dir = STORAGE_DIR / "exports" / f"project_{project_id}_{task_id}"
    episodes_dir = work_dir / "episodes"
    episodes_dir.mkdir(parents=True, exist_ok=True)

    try:
        async with factory() as db:
            project = await db.get(Project, project_id)
            if not project:
                raise RuntimeError("项目不存在")

            stmt = select(Episode).where(Episode.project_id == project_id).order_by(Episode.episode_number)
            if end_episode is not None:
                stmt = stmt.where(Episode.episode_number >= start_episode, Episode.episode_number <= end_episode)
            else:
                stmt = stmt.where(Episode.episode_number >= start_episode)

            result = await db.execute(stmt)
            episodes = result.scalars().all()
            if not episodes:
                raise RuntimeError("没有可导出的分集")

            await db.commit()
            await _update_video_task(task_id, total=len(episodes) + 2, current="收集已合成分集...")

            manifest = {
                "project_id": project.id,
                "project_title": project.title,
                "exported_at": datetime.utcnow().isoformat(),
                "episodes": [],
                "missing": [],
            }

            done = 0
            for ep in episodes:
                sb_stmt = select(Storyboard).where(
                    Storyboard.episode_id == ep.id,
                    Storyboard.composed_video_url.is_not(None),
                ).order_by(Storyboard.shot_number)
                sb_result = await db.execute(sb_stmt)
                sb = sb_result.scalars().first()
                await db.commit()
                if not sb or not sb.composed_video_url:
                    manifest["missing"].append({
                        "episode_number": ep.episode_number,
                        "reason": "该集还没有合成成片",
                    })
                    done += 1
                    await _update_video_task(task_id, done=done, current=f"第 {ep.episode_number} 集未合成，跳过")
                    continue

                compose_decision = await media_artifact.evaluate_reuse(
                    db,
                    kind="composed_video",
                    storyboard_id=sb.id,
                    expected_token=sb.media_generation_token,
                )
                await db.commit()
                if compose_decision == media_artifact.REUSE_STALE:
                    manifest["missing"].append({
                        "episode_number": ep.episode_number,
                        "reason": "成片产物已过期，需重新合成",
                    })
                    done += 1
                    await _update_video_task(task_id, done=done, current=f"第 {ep.episode_number} 集成片过期，跳过")
                    continue

                source = STORAGE_DIR / sb.composed_video_url.removeprefix("/storage/")
                if not source.exists():
                    manifest["missing"].append({
                        "episode_number": ep.episode_number,
                        "reason": "成片文件不存在",
                    })
                    done += 1
                    await _update_video_task(task_id, done=done, current=f"第 {ep.episode_number} 集文件缺失，跳过")
                    continue

                filename = f"EP{ep.episode_number:03}_{_safe_name(ep.title or project.title)}.mp4"
                target = episodes_dir / filename
                shutil.copyfile(source, target)
                manifest["episodes"].append({
                    "episode_number": ep.episode_number,
                    "title": ep.title or "",
                    "file": f"episodes/{filename}",
                })
                done += 1
                await _update_video_task(task_id, done=done, current=f"已加入第 {ep.episode_number} 集")

            manifest_path = work_dir / "manifest.json"
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            await _update_video_task(task_id, done=len(episodes) + 1, current="生成导出清单...")

            if not manifest["episodes"]:
                raise RuntimeError("没有已合成的分集可导出，请先在工作台合成至少一集")

            zip_path = work_dir.with_suffix(".zip")
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(manifest_path, "manifest.json")
                for item in manifest["episodes"]:
                    zf.write(work_dir / item["file"], item["file"])

            await _update_video_task(
                task_id,
                status="done",
                done=len(episodes) + 2,
                current="全集导出完成",
                result={
                    "zip_url": _storage_url(zip_path),
                    "manifest_url": _storage_url(manifest_path),
                    "episode_count": len(manifest["episodes"]),
                    "missing_count": len(manifest["missing"]),
                },
            )
    except Exception as e:
        await _update_video_task(task_id, status="failed", error=str(e)[:1200], current="全集导出失败")


# ── APIs ──

async def _run_batch_first_frames(
    task_id: str,
    episode_id: int,
    force: bool = False,
    start_shot: int | None = None,
    end_shot: int | None = None,
    generate_last_frame: bool = True,
):
    """后台批量生成一集分镜首帧（及可选尾帧）。"""
    try:
        factory = get_session_factory()
        async with factory() as db:
            manager = AIManager(db)
            try:
                image_provider = await manager.get_image_provider()
            except ValueError as exc:
                await _update_video_task(task_id, status="failed", error=str(exc))
                return

            episode = await db.get(Episode, episode_id)
            if not episode:
                await _update_video_task(task_id, status="failed", error="集不存在")
                return
            project_id = episode.project_id

            storyboard_rows = list(
                (
                    await db.execute(
                        select(Storyboard.id, Storyboard.shot_number)
                        .where(Storyboard.episode_id == episode_id)
                        .order_by(Storyboard.shot_number)
                    )
                ).all()
            )
            if not storyboard_rows:
                await _update_video_task(task_id, status="failed", error="该集无分镜数据")
                return

            targets = [
                (storyboard_id, shot_number)
                for storyboard_id, shot_number in storyboard_rows
                if (start_shot is None or shot_number >= start_shot)
                and (end_shot is None or shot_number <= end_shot)
            ]
            total = len(targets)
            await _update_video_task(task_id, total=total, current="准备生成分镜图…")

            done = 0
            skipped = 0
            failures: list[str] = []
            shot_results: list[dict] = []
            prev_first: str | None = None

            for storyboard_id, stable_shot_number in targets:
                previous_first_frame: str | None = None
                try:
                    shot_number = stable_shot_number
                    sb = (
                        await db.execute(
                            select(Storyboard)
                            .options(selectinload(Storyboard.characters))
                            .where(Storyboard.id == storyboard_id)
                        )
                    ).scalar_one_or_none()
                    if sb is None:
                        raise RuntimeError("分镜不存在")

                    shot_number = sb.shot_number
                    previous_first_frame = sb.first_frame_image
                    await _update_video_task(
                        task_id,
                        current=f"正在生成镜头 {shot_number} 分镜图…",
                        done=done,
                    )
                    first_was_current = await _has_current_canonical_first_frame(
                        db, sb
                    )
                    retrying_failed_image = sb.status == "image_failed"
                    already_ready = await _has_reusable_storyboard_frames(
                        db,
                        sb,
                        generate_last_frame=generate_last_frame,
                    )
                    if already_ready and not force:
                        skipped += 1
                        done += 1
                        prev_first = sb.first_frame_image or prev_first
                        shot_results.append({
                            "shot_number": shot_number,
                            "status": "skipped",
                            "first_frame_image": sb.first_frame_image,
                            "last_frame_image": sb.last_frame_image,
                        })
                        await _update_video_task(
                            task_id,
                            done=done,
                            current=f"镜头 {shot_number} 已有分镜图，跳过",
                        )
                        continue

                    project_characters = list(
                        (
                            await db.execute(
                                select(Character).where(
                                    Character.project_id == project_id
                                )
                            )
                        ).scalars().all()
                    )
                    refs = _prioritized_reference_images(
                        sb, prev_first, project_characters
                    )
                    first_url = await _ensure_shot_first_frame(
                        db,
                        sb,
                        image_provider,
                        refs,
                        force=force,
                        strict_canonical=True,
                        episode_id=episode_id,
                    )
                    if not first_url:
                        raise RuntimeError("首帧生成未返回图片")

                    # The canonical first-frame finalizer may expire the entire
                    # identity map. Refresh before reading or mutating the ORM
                    # instance again.
                    await db.refresh(sb)
                    localized = await _localize_shot_image(
                        first_url, episode_id, shot_number
                    )
                    if localized and localized != sb.first_frame_image:
                        sb.first_frame_image = localized
                        first_url = localized
                        await db.commit()

                    last_url = None
                    if generate_last_frame:
                        last_url = await _ensure_shot_last_frame(
                            db,
                            sb,
                            image_provider,
                            episode_id=episode_id,
                            force=(
                                force
                                or not first_was_current
                                or retrying_failed_image
                            ),
                        )
                        if not last_url:
                            raise RuntimeError("尾帧生成未返回图片")
                        await db.refresh(sb)

                    if sb.status in (
                        "pending",
                        "prepped",
                        "image_failed",
                        "video_failed",
                    ) or not sb.status:
                        sb.status = "image_ready"
                        await db.commit()

                    done += 1
                    prev_first = first_url or prev_first
                    shot_results.append({
                        "shot_number": shot_number,
                        "status": "ready",
                        "first_frame_image": first_url,
                        "last_frame_image": last_url,
                    })
                    await _update_video_task(task_id, done=done)
                except Exception as exc:
                    error_text = str(exc)
                    await db.rollback()
                    failed_storyboard = await db.get(Storyboard, storyboard_id)
                    if failed_storyboard is not None:
                        failed_storyboard.status = "image_failed"
                        await db.commit()
                    message = (
                        f"镜头 {shot_number} 分镜图失败: "
                        f"{error_text[:200]}"
                    )
                    failures.append(message)
                    shot_results.append({
                        "shot_number": shot_number,
                        "status": "failed",
                        "error": error_text[:300],
                    })
                    await _update_video_task(
                        task_id, failed=len(failures), current=message[:120]
                    )
                    if previous_first_frame:
                        prev_first = previous_first_frame

            status = "done" if not failures else ("done" if done > 0 else "failed")
            await _update_video_task(
                task_id,
                status=status,
                done=done,
                failed=len(failures),
                current="分镜图生成完成" if not failures else f"完成（失败 {len(failures)}）",
                result={
                    "generated": done - skipped,
                    "skipped": skipped,
                    "failed": len(failures),
                    "shots": shot_results,
                    "errors": failures[:20],
                },
                error=("; ".join(failures[:3]) if failures and done == 0 else None),
            )
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"[:1200]
        await _update_video_task(
            task_id,
            status="failed",
            current="分镜图生成失败",
            error=error_text,
        )


@router.post("/generate")
async def generate_video(req: VideoGenerateRequest, db: AsyncSession = Depends(get_db)):
    """为单个分镜提交视频生成任务"""
    result = await db.execute(
        select(Storyboard).options(selectinload(Storyboard.characters)).where(Storyboard.id == req.storyboard_id)
    )
    sb = result.scalar_one_or_none()
    if not sb:
        raise HTTPException(404, "分镜不存在")

    production_run = None
    if req.production_run_id:
        production_run = await db.get(ComicProductionRun, req.production_run_id)
        if (
            not production_run
            or production_run.episode_id != sb.episode_id
            or production_run.stage != "clips"
        ):
            raise HTTPException(422, "视频任务与生产运行不匹配")

    terminal_run_statuses = {"cancelled", "succeeded", "failed", "partial", "interrupted"}

    async def refresh_terminal_run_status() -> str | None:
        if not production_run:
            return None
        await db.refresh(production_run, attribute_names=["status"])
        return production_run.status if production_run.status in terminal_run_statuses else None

    async def terminal_submission_response(
        terminal_status: str,
        *,
        api_task_id: str = "",
        api_video_id: str = "",
        provider=None,
    ) -> dict:
        api_query_id = api_video_id or api_task_id
        video_provider, video_model = _video_provider_identity(provider)
        if api_query_id:
            # 仅保留精确 owner 让迟到 poll 按 terminal policy 被忽略；不改当前媒体/状态/summary。
            assign_video_task_owner(
                sb,
                api_task_id=api_query_id,
                provider=provider,
                run_id=production_run.id,
            )
            await db.commit()
            schedule_video_poll(sb.id, api_query_id, provider)
            return {
                "storyboard_id": sb.id,
                "api_task_id": api_task_id,
                **({"api_video_id": api_video_id} if api_video_id else {}),
                **({"provider": video_provider} if video_provider else {}),
                **({"model": video_model} if video_model else {}),
                "status": "submitted",
                "cancelled": terminal_status == "cancelled",
            }
        return {
            "storyboard_id": sb.id,
            "status": "cancelled" if terminal_status == "cancelled" else terminal_status,
            "cancelled": terminal_status == "cancelled",
        }

    if sb.video_url and not req.force:
        decision = await media_artifact.evaluate_reuse(
            db,
            kind="video",
            storyboard_id=sb.id,
            expected_token=sb.media_generation_token,
        )
        if decision != media_artifact.REUSE_STALE:
            if sb.status not in ("video_ready", "composed", "done"):
                sb.status = "video_ready"
            await db.commit()
            return {
                "storyboard_id": sb.id,
                "status": "succeeded",
                "video_url": sb.video_url,
                "reused": True,
            }
        # identity-critical 且无新鲜产物凭证：URL 非空不算成功，落到重新生成。
        await db.commit()
    # 新提交开始即使旧 poll 失去所有权；拿到新 task_id 后再写入精确 owner。
    clear_video_task_owner(sb)
    clear_video_failure(sb, clear_candidate=False)
    await db.commit()

    manager = AIManager(db)
    try:
        provider = await manager.get_video_provider()
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        image_provider = await manager.get_image_provider()
    except ValueError:
        image_provider = None
    video_provider, video_model = _video_provider_identity(provider)

    episode_result = await db.execute(
        select(Storyboard).where(Storyboard.episode_id == sb.episode_id).order_by(Storyboard.shot_number)
    )
    episode_storyboards = episode_result.scalars().all()
    prev_sb = None
    for idx, item in enumerate(episode_storyboards):
        if item.id == sb.id and idx > 0:
            prev_sb = episode_storyboards[idx - 1]
            break

    if not (sb.video_prompt or "").strip():
        ensure_storyboard_video_prompt(sb, prev_sb)
        await db.commit()

    episode = await db.get(Episode, sb.episode_id)
    project_characters: list[Character] = []
    if episode:
        project_characters = (
            await db.execute(select(Character).where(Character.project_id == episode.project_id))
        ).scalars().all()

    # 收集角色参考图；已锁定的分镜首帧优先作为视频起始帧。
    reference_images = _prioritized_reference_images(sb, all_characters=project_characters)

    image_url = None
    work_dir = STORAGE_DIR / "temp" / f"single_{sb.id}"
    work_dir.mkdir(parents=True, exist_ok=True)
    prev_frame = None
    if prev_sb and _should_use_previous_frame(sb):
        if prev_sb.video_url:
            prev_frame = await _extract_last_frame(prev_sb.video_url, work_dir, prev_sb.shot_number)
        if not prev_frame and prev_sb.last_frame_image:
            prev_frame = prev_sb.last_frame_image
        if prev_frame:
            reference_images = _prioritized_reference_images(sb, prev_frame, project_characters)

    locked_first = (
        sb.first_frame_image
        and not is_character_reference_image(sb.first_frame_image, reference_images)
    )
    if locked_first:
        image_url = sb.first_frame_image
    elif prev_frame:
        image_url = prev_frame
    else:
        image_url = await _ensure_shot_first_frame(
            db,
            sb,
            image_provider,
            reference_images,
            force=False,
            episode_id=sb.episode_id,
        )
    if sb.last_frame_image and sb.last_frame_image not in reference_images:
        reference_images = _dedupe_urls([*reference_images, sb.last_frame_image])

    try:
        result, _ = await _submit_video_with_safe_fallback(provider, sb, prev_sb, image_url, reference_images)
    except Exception as exc:
        terminal_status = await refresh_terminal_run_status()
        if terminal_status:
            return await terminal_submission_response(terminal_status)
        if req.force:
            sb.video_url = None
        sb.status = "video_failed"
        set_video_failure(
            sb,
            code="provider_failed",
            message="视频任务提交失败",
            details={
                **({"provider": video_provider} if video_provider else {}),
                **({"model": video_model} if video_model else {}),
                "upstream_message": str(exc)[:300],
            },
        )
        await db.commit()
        raise HTTPException(502, str(exc)[:1000])

    api_task_id = result.get("task_id", "")
    api_video_id = result.get("video_id", "")
    api_query_id = video_query_id(result)
    video_url = result.get("video_url", "")
    terminal_status = await refresh_terminal_run_status()
    if terminal_status:
        return await terminal_submission_response(
            terminal_status,
            api_task_id=api_task_id,
            api_video_id=api_video_id,
            provider=provider,
        )
    if video_url:
        candidate_task_id = api_query_id or api_task_id or (
            "immediate-" + hashlib.sha256(str(video_url).encode("utf-8")).hexdigest()[:16]
        )
        try:
            candidate_url = await persist_video_candidate(
                sb.id,
                candidate_task_id,
                str(video_url),
            )
        except Exception:
            sb.status = "video_failed"
            set_video_failure(
                sb,
                code="candidate_persistence_failed",
                message="视频已生成，但保存本地候选失败",
                details={
                    **({"provider": video_provider} if video_provider else {}),
                    **({"model": video_model} if video_model else {}),
                },
            )
            await db.commit()
            raise HTTPException(502, "视频已生成，但保存本地候选失败")
        format_check = await _verify_native_portrait_video(candidate_url, work_dir / "format_immediate", sb.shot_number)
        terminal_status = await refresh_terminal_run_status()
        if terminal_status:
            return await terminal_submission_response(terminal_status)
        if not format_check.get("ok"):
            sb.video_url = None
            sb.status = "video_failed"
            set_video_failure(
                sb,
                code="format_failed",
                message=format_check.get("error") or "视频格式不合格",
                details={
                    "width": format_check.get("width"),
                    "height": format_check.get("height"),
                    **({"provider": video_provider} if video_provider else {}),
                    **({"model": video_model} if video_model else {}),
                },
                candidate_url=candidate_url,
            )
            await db.commit()
            raise HTTPException(502, format_check.get("error") or "源素材不是原生竖屏")
        immediate_face_qc = await _run_video_face_qc(sb.id, candidate_url)
        if not immediate_face_qc.get("ok"):
            sb.video_url = None
            sb.status = "video_failed"
            flags = [str(flag) for flag in (immediate_face_qc.get("flags") or [])]
            set_video_failure(
                sb,
                code="face_qc_failed",
                message="角色一致性检查未通过",
                details={
                    "flags": flags,
                    "reasons": _face_qc_reasons(flags),
                    "prompt_suffix": immediate_face_qc.get("prompt_suffix", ""),
                    "qc": immediate_face_qc.get("details") or {},
                    **({"provider": video_provider} if video_provider else {}),
                    **({"model": video_model} if video_model else {}),
                },
                candidate_url=candidate_url,
            )
            await db.commit()
            raise HTTPException(502, "角色一致性检查未通过")
        sb.video_url = candidate_url
        sb.status = "video_ready"
        clear_video_failure(sb, clear_candidate=True)
        clear_video_task_owner(sb)
        await db.commit()
        return {
            "storyboard_id": sb.id,
            "status": "succeeded",
            "video_url": candidate_url,
            **({"provider": video_provider} if video_provider else {}),
            **({"model": video_model} if video_model else {}),
        }
    if not api_query_id:
        if req.force:
            sb.video_url = None
        sb.status = "video_failed"
        set_video_failure(
            sb,
            code="provider_missing_output",
            message="视频接口未返回任务 ID 或视频地址",
            details={
                **({"provider": video_provider} if video_provider else {}),
                **({"model": video_model} if video_model else {}),
            },
        )
        clear_video_task_owner(sb)
        await db.commit()
        raise HTTPException(502, "视频接口未返回任务 ID，无法开始轮询")

    if production_run:
        # 其它镜头的 callback 可能在本次 provider 提交期间更新 summary；先刷新再合并。
        await db.refresh(
            production_run,
            attribute_names=["output_summary", "total_count", "completed_count", "failed_count", "status"],
        )
        if production_run.status in terminal_run_statuses:
            return await terminal_submission_response(
                production_run.status,
                api_task_id=api_task_id,
                api_video_id=api_video_id,
                provider=provider,
            )
        summary = dict(production_run.output_summary or {})
        items = [
            item
            for item in (summary.get("items") or [])
            if isinstance(item, dict) and item.get("storyboard_id") != sb.id
        ]
        items.append({
            "storyboard_id": sb.id,
            "shot_number": sb.shot_number,
            "api_task_id": api_task_id,
            **({"api_video_id": api_video_id} if api_video_id else {}),
            **({"provider": video_provider} if video_provider else {}),
            **({"model": video_model} if video_model else {}),
            "status": "submitted",
        })
        summary["items"] = items
        if video_provider:
            summary["video_provider"] = video_provider
        if video_model:
            summary["video_model"] = video_model
        if "submissions_complete" not in summary:
            summary["submissions_complete"] = True
        expected_target_count = max(
            int(summary.get("expected_target_count") or 0),
            int(production_run.total_count or 0),
            len(items),
        )
        summary = recount_video_clip_summary(
            summary,
            expected_target_count=expected_target_count,
        )
        production_run.output_summary = summary
        production_run.total_count = expected_target_count
    if req.force:
        sb.video_url = None
    sb.status = "video_pending"
    assign_video_task_owner(
        sb,
        api_task_id=api_query_id,
        provider=provider,
        run_id=production_run.id if production_run else None,
    )
    await db.commit()

    # 启动后台轮询
    schedule_video_poll(sb.id, api_query_id, provider)

    return {
        "storyboard_id": sb.id,
        "api_task_id": api_task_id,
        **({"api_video_id": api_video_id} if api_video_id else {}),
        **({"provider": video_provider} if video_provider else {}),
        **({"model": video_model} if video_model else {}),
        "status": "submitted",
    }


@router.post("/batch")
async def batch_generate_video(req: BatchVideoRequest, background_tasks: BackgroundTasks):
    """批量生成一集所有分镜的视频"""
    task_id = _init_video_task("batch_video", total=0, label=f"Episode {req.episode_id} 视频", episode_id=req.episode_id)
    background_tasks.add_task(_run_batch_video, task_id, req.episode_id, req.force, req.start_shot, req.end_shot)
    return {"task_id": task_id}


@router.post("/batch-first-frames")
async def batch_generate_first_frames(req: BatchFirstFramesRequest, background_tasks: BackgroundTasks):
    """批量生成一集分镜首帧/尾帧，供后续镜头视频锁定人物。"""
    task_id = _init_video_task(
        "batch_first_frames",
        total=0,
        label=f"Episode {req.episode_id} 分镜图",
        episode_id=req.episode_id,
    )
    background_tasks.add_task(
        _run_batch_first_frames,
        task_id,
        req.episode_id,
        req.force,
        req.start_shot,
        req.end_shot,
        req.generate_last_frame,
    )
    return {"task_id": task_id}


def _storyboard_agnes_prompt(
    sb: Storyboard,
    *,
    style: str,
    aspect_ratio: str,
    no_bgm: bool,
    no_readable_text: bool,
) -> str:
    """把分镜字段编译为 Agnes Video 2.5 三段式提示词。"""
    character_names = [c.name for c in (sb.characters or []) if c.name]
    return build_agnes_storyboard_prompt(
        shot_number=sb.shot_number,
        shot_type=sb.shot_type,
        movement=sb.movement,
        action=sb.action,
        dialogue=sb.dialogue,
        description=sb.description,
        duration=sb.duration or 3.0,
        sound_effect=sb.sound_effect,
        character_names=character_names,
        protagonist=_storyboard_anchor_name(sb) or (character_names[0] if character_names else None),
        style=style,
        aspect_ratio=aspect_ratio,
        no_bgm=no_bgm,
        no_readable_text=no_readable_text,
    )


@router.post("/build-agnes-prompt")
async def build_agnes_prompt_for_storyboard(
    req: BuildAgnesPromptRequest,
    db: AsyncSession = Depends(get_db),
):
    """为单个分镜编译 Agnes Video 2.5 三段式提示词（可选落库）。"""
    result = await db.execute(
        select(Storyboard)
        .options(selectinload(Storyboard.characters))
        .where(Storyboard.id == req.storyboard_id)
    )
    sb = result.scalar_one_or_none()
    if not sb:
        raise HTTPException(404, "分镜不存在")

    existing = (sb.video_prompt or "").strip()
    reused = is_agnes_prompt(existing) and not req.force
    prompt = existing if reused else _storyboard_agnes_prompt(
        sb,
        style=req.style,
        aspect_ratio=req.aspect_ratio,
        no_bgm=req.no_bgm,
        no_readable_text=req.no_readable_text,
    )

    persisted = False
    if req.persist and not reused:
        sb.video_prompt = prompt
        await db.commit()
        persisted = True

    return {
        "storyboard_id": sb.id,
        "shot_number": sb.shot_number,
        "prompt": prompt,
        "word_count": len(prompt),
        "format": AGNES_PROMPT_V1,
        "reused": reused,
        "persisted": persisted,
    }


@router.post("/batch-agnes-prompts")
async def batch_build_agnes_prompts(
    req: BatchAgnesPromptsRequest,
    db: AsyncSession = Depends(get_db),
):
    """为一集所有分镜批量编译 Agnes 三段式提示词。"""
    stmt = (
        select(Storyboard)
        .options(selectinload(Storyboard.characters))
        .where(Storyboard.episode_id == req.episode_id)
        .order_by(Storyboard.shot_number)
    )
    if req.start_shot is not None:
        stmt = stmt.where(Storyboard.shot_number >= req.start_shot)
    if req.end_shot is not None:
        stmt = stmt.where(Storyboard.shot_number <= req.end_shot)

    result = await db.execute(stmt)
    storyboards = list(result.scalars().all())
    if not storyboards:
        raise HTTPException(404, "该剧集下没有分镜")

    items: list[dict] = []
    dirty = False
    for sb in storyboards:
        existing = (sb.video_prompt or "").strip()
        reused = is_agnes_prompt(existing) and not req.force
        prompt = existing if reused else _storyboard_agnes_prompt(
            sb,
            style=req.style,
            aspect_ratio=req.aspect_ratio,
            no_bgm=req.no_bgm,
            no_readable_text=req.no_readable_text,
        )
        persisted = False
        if req.persist and not reused:
            sb.video_prompt = prompt
            persisted = True
            dirty = True
        items.append({
            "storyboard_id": sb.id,
            "shot_number": sb.shot_number,
            "prompt": prompt,
            "word_count": len(prompt),
            "reused": reused,
            "persisted": persisted,
        })

    if dirty:
        await db.commit()

    return {
        "episode_id": req.episode_id,
        "format": AGNES_PROMPT_V1,
        "count": len(items),
        "reused_count": sum(1 for i in items if i["reused"]),
        "items": items,
    }


@router.post("/{storyboard_id}/accept-candidate")
async def accept_video_candidate(
    storyboard_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Explicitly promote a rejected paid candidate without invoking a provider."""
    sb = await db.get(Storyboard, storyboard_id)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    if sb.status == "video_pending" or sb.current_video_task_id:
        raise HTTPException(409, "当前仍有视频任务在生成，不能采用旧候选")
    candidate_url = (sb.video_candidate_url or "").strip()
    if not candidate_url:
        raise HTTPException(409, "没有可采用的候选视频")

    accepted_at = datetime.utcnow().isoformat()
    original_failure = serialize_video_failure(sb)
    canonical = await media_artifact.record_and_finalize_current(
        db,
        kind="video",
        generator="dramaforge:video:manual-candidate-acceptance",
        generation_token=sb.media_generation_token,
        url=candidate_url,
        storyboard_id=sb.id,
        metadata={
            "manual_qc_override": True,
            "candidate_source": candidate_url,
            "accepted_at": accepted_at,
            "original_video_failure": original_failure,
        },
    )
    sb.video_url = candidate_url
    sb.video_artifact_id = canonical.artifact_id
    sb.status = "video_ready"
    clear_video_task_owner(sb)
    clear_video_failure(sb, clear_candidate=True)
    await mark_downstream_stale(
        db,
        sb.episode_id,
        "clips",
        shot_numbers=[sb.shot_number],
        reason="人工采用视频候选",
    )
    await db.commit()
    return storyboard_video_status_payload(sb)


@router.post("/compose")
async def compose_episode(req: ComposeEpisodeRequest, background_tasks: BackgroundTasks):
    """把一集分镜视频拼成竖屏 MP4，并生成 SRT 字幕"""
    task_id = _init_video_task("compose", total=0, label=f"Episode {req.episode_id} 成片合成", episode_id=req.episode_id)
    background_tasks.add_task(
        _run_compose_episode,
        task_id,
        req.episode_id,
        req.burn_subtitles,
        req.include_tts,
        req.include_bgm,
        req.include_ai_watermark,
    )
    return {"task_id": task_id}


@router.post("/export-project")
async def export_project(req: ExportProjectRequest, background_tasks: BackgroundTasks):
    """导出项目内已合成的分集 MP4，生成 ZIP 和 manifest 清单"""
    task_id = _init_video_task("export", total=0, label=f"Project {req.project_id} 全集导出", project_id=req.project_id)
    background_tasks.add_task(
        _run_export_project,
        task_id,
        req.project_id,
        req.start_episode,
        req.end_episode,
    )
    return {"task_id": task_id}


@router.get("/task/{task_id}")
async def get_video_task(task_id: str):
    """查询视频任务进度"""
    task = _video_tasks.get(task_id)
    if not task:
        task = await _load_persisted_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    # 实时计算已用时间
    if task.get("started_at"):
        elapsed = (datetime.now() - datetime.fromisoformat(task["started_at"])).total_seconds()
        task["elapsed_seconds"] = int(elapsed)
    return task


@router.get("/status/{storyboard_id}")
async def get_storyboard_video_status(storyboard_id: int, db: AsyncSession = Depends(get_db)):
    """查询单个分镜的视频状态及进度详情"""
    sb = await db.get(Storyboard, storyboard_id)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    result = storyboard_video_status_payload(sb)
    progress = _storyboard_progress.get(storyboard_id)
    if progress:
        result["progress"] = progress
    return result
