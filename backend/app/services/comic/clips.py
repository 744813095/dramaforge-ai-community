"""Generate per-shot comic clips with local motion or the configured AI video provider."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional, Sequence

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import STORAGE_DIR
from ...models.storyboard import Storyboard
from ..media.constants import COMIC_LOCAL_CLIP_SIZE
from .dynamic_strategy import choose_dynamic_strategy
from .parallax import render_shot_visual
from .production_state import mark_downstream_stale
from .. import media_artifact
from .story_quality import classify_key_shot

Progress = Optional[Callable[[int, int, str], Awaitable[None]]]


def resolve_clip_strategy(package, next_shot_position: int = 1, total_shots: int = 1) -> dict:
    """Expose risk-based clip routing for stage/quality loop callers."""
    # Prefer explicit character_count; never use len(reference_assets) (includes scene/prev).
    raw_count = getattr(package, "character_count", None)
    if raw_count is None:
        caps = getattr(getattr(package, "quality_policy", None), "required_capabilities", None) or []
        raw_count = 1 if "identity_lock" in caps else 0
    character_count = int(raw_count or 0)
    # classify_key_shot expects storyboard-like action/description/dialogue.
    storyboard_view = SimpleNamespace(
        action=getattr(package, "action", None) or getattr(package, "intent", None),
        description=getattr(package, "description", None) or getattr(package, "intent", None),
        dialogue=getattr(package, "dialogue", None) or getattr(package, "spoken_text", None),
        beat=getattr(package, "beat", None),
        shot_type=getattr(package, "shot_type", None) or getattr(package, "visual_type", None),
        motion=getattr(package, "motion", None),
    )
    key = classify_key_shot(storyboard_view, next_shot_position, total_shots)
    decision = choose_dynamic_strategy(package, key_shot=key, character_count=character_count)
    return decision.model_dump(mode="json")


async def _local_image_path(url: str) -> Path:
    if url.startswith("/storage/"):
        return STORAGE_DIR / url.removeprefix("/storage/")
    return Path(url)


def _authorization_blocked_result(authorization: Any, *, ai: bool = False) -> dict:
    codes = list(getattr(authorization, "blocker_codes", ()) or ())
    if not codes:
        codes = ["storyboard_quality_changed"]
    result = {
        "total": 0,
        "completed": 0,
        "failed": 0,
        "failures": [],
        "items": [],
        "quality_blocked": True,
        "repair_codes": codes,
        "warnings": ["storyboard_quality_blocked: " + ",".join(codes)],
        "storyboard_quality": getattr(authorization, "storyboard_quality", {}),
    }
    if ai:
        result["pending"] = 0
    return result


async def _authorized_storyboards(
    db: AsyncSession,
    episode_id: int,
    storyboards: Sequence[Any] | None,
    authorization: Any,
    *,
    ai: bool = False,
) -> tuple[tuple[Any, ...], Any, dict | None]:
    """Resolve and revalidate one authorization-owned immutable snapshot."""
    from .pipeline import (
        PaidMediaAuthorization,
        paid_media_authorization,
        paid_media_authorization_is_current,
    )

    current_authorization = authorization
    if current_authorization is None:
        current_authorization = await paid_media_authorization(db, episode_id)
    if not isinstance(current_authorization, PaidMediaAuthorization):
        return (), current_authorization, _authorization_blocked_result(
            current_authorization, ai=ai
        )
    if current_authorization.blocker_codes:
        return (), current_authorization, _authorization_blocked_result(
            current_authorization, ai=ai
        )
    authorized_snapshot = current_authorization.storyboard_snapshot
    supplied_snapshot = (
        tuple(storyboards) if storyboards is not None else authorized_snapshot
    )
    if supplied_snapshot != authorized_snapshot or not await paid_media_authorization_is_current(
        db, episode_id, current_authorization
    ):
        return (), current_authorization, _authorization_blocked_result(
            current_authorization, ai=ai
        )
    return supplied_snapshot, current_authorization, None


async def render_local_clips(
    db: AsyncSession,
    episode_id: int,
    shot_numbers: Optional[list[int]] = None,
    *,
    force: bool = False,
    use_parallax: bool = False,
    on_progress: Progress = None,
    storyboards: Sequence[Any] | None = None,
    authorization: Any = None,
) -> dict:
    storyboards, authorization, blocked = await _authorized_storyboards(
        db, episode_id, storyboards, authorization
    )
    if blocked:
        return blocked
    if shot_numbers is None:
        targets = list(storyboards)
    else:
        selected = set(shot_numbers)
        targets = [sb for sb in storyboards if sb.shot_number in selected]
    completed = 0
    failed: list[dict] = []
    items: list[dict] = []
    output_dir = STORAGE_DIR / "comic_clips" / f"episode_{episode_id}"
    output_dir.mkdir(parents=True, exist_ok=True)

    for index, sb in enumerate(targets, 1):
        if on_progress:
            await on_progress(index - 1, len(targets), f"本地渲染镜头 {sb.shot_number}")
        if sb.video_url and not force:
            decision = await media_artifact.evaluate_reuse(
                db,
                kind="video",
                storyboard_id=sb.id,
                expected_token=sb.media_generation_token,
            )
            if decision != media_artifact.REUSE_STALE:
                completed += 1
                items.append({"shot_number": sb.shot_number, "status": "skipped", "video_url": sb.video_url})
                continue
        if not sb.first_frame_image:
            failed.append({"shot_number": sb.shot_number, "error": "缺少分镜图片"})
            await db.execute(
                update(Storyboard)
                .where(Storyboard.id == sb.id, Storyboard.episode_id == episode_id)
                .values(status="video_failed")
            )
            continue
        try:
            image_path = await _local_image_path(sb.first_frame_image)
            if not image_path.exists():
                raise FileNotFoundError(f"图片不存在: {image_path}")
            clip_path = output_dir / f"shot_{sb.shot_number:03}_local.mp4"
            from .pipeline import paid_media_authorization_is_current

            if not await paid_media_authorization_is_current(
                db, episode_id, authorization
            ):
                return _authorization_blocked_result(authorization)
            await render_shot_visual(
                image_path, sb.motion or {"type": "static"}, max(2.0, sb.duration or 2.5),
                clip_path, size=COMIC_LOCAL_CLIP_SIZE, use_parallax=use_parallax,
                layers=sb.layers, cache_dir=output_dir / "_layers",
            )
            video_url = "/storage/" + clip_path.relative_to(STORAGE_DIR).as_posix()
            await db.execute(
                update(Storyboard)
                .where(Storyboard.id == sb.id, Storyboard.episode_id == episode_id)
                .values(video_url=video_url, status="video_ready")
            )
            await mark_downstream_stale(
                db,
                episode_id,
                "clips",
                shot_numbers=[sb.shot_number],
                reason="镜头视频已更新",
            )
            completed += 1
            items.append({"shot_number": sb.shot_number, "status": "ready", "video_url": video_url})
            await db.commit()
        except Exception as exc:
            await db.execute(
                update(Storyboard)
                .where(Storyboard.id == sb.id, Storyboard.episode_id == episode_id)
                .values(status="video_failed")
            )
            failed.append({"shot_number": sb.shot_number, "error": str(exc)[:500]})
            await db.commit()
        if on_progress:
            await on_progress(index, len(targets), f"镜头 {sb.shot_number} 处理完成")
    return {"total": len(targets), "completed": completed, "failed": len(failed), "failures": failed, "items": items}


async def generate_ai_clips(
    db: AsyncSession,
    episode_id: int,
    shot_numbers: Optional[list[int]] = None,
    *,
    force: bool = False,
    run_id: str | None = None,
    on_progress: Progress = None,
    storyboards: Sequence[Any] | None = None,
    authorization: Any = None,
) -> dict:
    storyboards, authorization, blocked = await _authorized_storyboards(
        db, episode_id, storyboards, authorization, ai=True
    )
    if blocked:
        return blocked
    if shot_numbers is None:
        targets = storyboards
    else:
        selected = set(shot_numbers)
        targets = [sb for sb in storyboards if sb.shot_number in selected]
    completed = 0
    pending = 0
    failures: list[dict] = []
    items: list[dict] = []
    for index, sb in enumerate(targets, 1):
        if on_progress:
            await on_progress(index - 1, len(targets), f"提交 AI 镜头 {sb.shot_number}")
        if not sb.first_frame_image:
            failures.append({"shot_number": sb.shot_number, "error": "缺少分镜图片"})
            continue
        try:
            from .authorized_video import submit_authorized_ai_clip
            from .pipeline import (
                StoryboardAuthorizationChanged,
                paid_media_authorization_is_current,
            )

            if not await paid_media_authorization_is_current(
                db, episode_id, authorization
            ):
                return _authorization_blocked_result(authorization, ai=True)
            result = await submit_authorized_ai_clip(
                db,
                sb,
                authorization,
                force=force,
                run_id=run_id,
            )
            status = result.get("status")
            if status == "succeeded":
                completed += 1
                await mark_downstream_stale(
                    db,
                    episode_id,
                    "clips",
                    shot_numbers=[sb.shot_number],
                    reason="镜头视频已更新",
                )
            else:
                pending += 1
            items.append({"shot_number": sb.shot_number, **result})
        except StoryboardAuthorizationChanged:
            return _authorization_blocked_result(authorization, ai=True)
        except Exception as exc:
            failures.append({"shot_number": sb.shot_number, "error": str(exc)[:500]})
        if on_progress:
            await on_progress(index, len(targets), f"镜头 {sb.shot_number} 已提交")
    return {"total": len(targets), "completed": completed, "pending": pending, "failed": len(failures), "failures": failures, "items": items}
