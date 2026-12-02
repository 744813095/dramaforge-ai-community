"""Snapshot-bound comic AI-video submission.

The public video API is intentionally ID based.  Comic paid-media callers use this
internal boundary instead so provider payloads are built only from one immutable
``PaidMediaAuthorization`` snapshot and its token is checked before every submit.
"""

from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...ai.providers.video_provider import video_query_id
from ...config import STORAGE_DIR
from ...models.comic_production import ComicProductionRun
from ...models.storyboard import Storyboard
from .. import media_artifact
from .authorization import StoryboardAuthorizationChanged
from .pipeline import (
    FrozenStoryboardSnapshot,
    PaidMediaAuthorization,
)


async def _require_current(
    db: AsyncSession,
    episode_id: int,
    authorization: PaidMediaAuthorization,
) -> None:
    from .pipeline import paid_media_authorization_is_current

    if not await paid_media_authorization_is_current(db, episode_id, authorization):
        raise StoryboardAuthorizationChanged("storyboard_quality_changed")


async def _current_row(
    db: AsyncSession,
    snapshot: FrozenStoryboardSnapshot,
) -> Storyboard:
    row = (await db.execute(
        select(Storyboard)
        .where(
            Storyboard.id == snapshot.id,
            Storyboard.episode_id == snapshot.episode_id,
        )
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if row is None:
        raise StoryboardAuthorizationChanged("storyboard_quality_changed")
    return row


async def submit_authorized_ai_clip(
    db: AsyncSession,
    snapshot: FrozenStoryboardSnapshot,
    authorization: PaidMediaAuthorization,
    *,
    force: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Submit one comic clip from frozen values without re-reading provider inputs."""

    if (
        not isinstance(authorization, PaidMediaAuthorization)
        or snapshot not in authorization.storyboard_snapshot
        or snapshot.episode_id <= 0
    ):
        raise StoryboardAuthorizationChanged("storyboard_quality_changed")
    await _require_current(db, snapshot.episode_id, authorization)

    production_run = None
    if run_id:
        production_run = await db.get(ComicProductionRun, run_id)
        if (
            production_run is None
            or production_run.episode_id != snapshot.episode_id
            or production_run.stage != "clips"
        ):
            raise ValueError("视频任务与生产运行不匹配")
        if production_run.status in {
            "cancelled", "succeeded", "failed", "partial", "interrupted",
        }:
            return {
                "storyboard_id": snapshot.id,
                "status": production_run.status,
                "cancelled": production_run.status == "cancelled",
            }

    if snapshot.video_url and not force:
        decision = await media_artifact.evaluate_reuse(
            db,
            kind="video",
            storyboard_id=snapshot.id,
            expected_token=snapshot.media_generation_token,
        )
        if decision != media_artifact.REUSE_STALE:
            return {
                "storyboard_id": snapshot.id,
                "status": "succeeded",
                "video_url": snapshot.video_url,
                "reused": True,
            }

    # Import provider-payload helpers lazily to keep the API module from becoming
    # the orchestration entry point.  Every helper below receives only frozen
    # value objects; mutable Storyboard rows are loaded only after submission.
    from ...api.video import (
        _extract_last_frame,
        _face_qc_reasons,
        _prioritized_reference_images,
        _run_video_face_qc,
        _should_use_previous_frame,
        _submit_video_with_safe_fallback,
        _verify_native_portrait_video,
        _video_provider_identity,
        assign_video_task_owner,
        clear_video_failure,
        clear_video_task_owner,
        persist_video_candidate,
        recount_video_clip_summary,
        schedule_video_poll,
        set_video_failure,
    )
    from ...api import video as video_api

    provider = await video_api.AIManager(db).get_video_provider()
    provider_name, model_name = _video_provider_identity(provider)
    previous = None
    for index, candidate in enumerate(authorization.storyboard_snapshot):
        if candidate.id == snapshot.id:
            if index > 0:
                previous = authorization.storyboard_snapshot[index - 1]
            break

    reference_images = _prioritized_reference_images(
        snapshot,
        all_characters=list(authorization.character_snapshot),
    )
    work_dir = STORAGE_DIR / "temp" / f"comic_snapshot_{snapshot.id}"
    work_dir.mkdir(parents=True, exist_ok=True)
    previous_frame = None
    if previous is not None and _should_use_previous_frame(snapshot):
        if previous.video_url:
            previous_frame = await _extract_last_frame(
                previous.video_url, work_dir, previous.shot_number
            )
        if not previous_frame and previous.last_frame_image:
            previous_frame = previous.last_frame_image
        if previous_frame:
            reference_images = _prioritized_reference_images(
                snapshot,
                previous_frame,
                list(authorization.character_snapshot),
            )
    image_url = snapshot.first_frame_image or previous_frame
    if not image_url:
        raise ValueError("缺少分镜图片")
    if snapshot.last_frame_image and snapshot.last_frame_image not in reference_images:
        reference_images = [*reference_images, snapshot.last_frame_image]

    async def _before_submit() -> None:
        await _require_current(db, snapshot.episode_id, authorization)

    try:
        result, _fallback = await _submit_video_with_safe_fallback(
            provider,
            snapshot,
            previous,
            image_url,
            reference_images,
            before_submit=_before_submit,
        )
    except StoryboardAuthorizationChanged:
        raise
    except Exception as exc:
        if production_run is not None:
            await db.refresh(production_run, attribute_names=["status"])
            if production_run.status in {
                "cancelled", "succeeded", "failed", "partial", "interrupted",
            }:
                return {
                    "storyboard_id": snapshot.id,
                    "status": production_run.status,
                    "cancelled": production_run.status == "cancelled",
                }
        await _require_current(db, snapshot.episode_id, authorization)
        row = await _current_row(db, snapshot)
        if force:
            row.video_url = None
        row.status = "video_failed"
        set_video_failure(
            row,
            code="provider_failed",
            message="视频任务提交失败",
            details={
                **({"provider": provider_name} if provider_name else {}),
                **({"model": model_name} if model_name else {}),
                "upstream_message": str(exc)[:300],
            },
        )
        await db.commit()
        raise

    # Provider output may arrive after a concurrent storyboard edit.  Never attach
    # such output to the changed row, even though the paid call is already in flight.
    await _require_current(db, snapshot.episode_id, authorization)
    api_task_id = str(result.get("task_id") or "")
    api_video_id = str(result.get("video_id") or "")
    api_query_id = video_query_id(result)
    video_url = str(result.get("video_url") or result.get("url") or "")

    row = await _current_row(db, snapshot)
    await _require_current(db, snapshot.episode_id, authorization)

    if video_url:
        candidate_task_id = api_query_id or api_task_id or (
            "immediate-" + hashlib.sha256(video_url.encode("utf-8")).hexdigest()[:16]
        )
        candidate_url = await persist_video_candidate(
            snapshot.id, candidate_task_id, video_url
        )
        format_check = await _verify_native_portrait_video(
            candidate_url, work_dir / "format_immediate", snapshot.shot_number
        )
        if production_run is not None:
            await db.refresh(production_run, attribute_names=["status"])
            if production_run.status in {
                "cancelled", "succeeded", "failed", "partial", "interrupted",
            }:
                return {
                    "storyboard_id": snapshot.id,
                    "status": production_run.status,
                    "cancelled": production_run.status == "cancelled",
                }
        if not format_check.get("ok"):
            row.status = "video_failed"
            set_video_failure(
                row,
                code="format_failed",
                message=format_check.get("error") or "视频格式不合格",
                details={
                    "width": format_check.get("width"),
                    "height": format_check.get("height"),
                    **({"provider": provider_name} if provider_name else {}),
                    **({"model": model_name} if model_name else {}),
                },
                candidate_url=candidate_url,
            )
            await db.commit()
            raise RuntimeError(format_check.get("error") or "源素材不是原生竖屏")
        face_qc = await _run_video_face_qc(snapshot.id, candidate_url)
        if not face_qc.get("ok"):
            flags = [str(flag) for flag in (face_qc.get("flags") or [])]
            row.status = "video_failed"
            set_video_failure(
                row,
                code="face_qc_failed",
                message="角色一致性检查未通过",
                details={
                    "flags": flags,
                    "reasons": _face_qc_reasons(flags),
                    "qc": face_qc.get("details") or {},
                    **({"provider": provider_name} if provider_name else {}),
                    **({"model": model_name} if model_name else {}),
                },
                candidate_url=candidate_url,
            )
            await db.commit()
            raise RuntimeError("角色一致性检查未通过")
        await _require_current(db, snapshot.episode_id, authorization)
        row.video_url = candidate_url
        row.status = "video_ready"
        clear_video_failure(row, clear_candidate=True)
        clear_video_task_owner(row)
        await db.commit()
        return {
            "storyboard_id": snapshot.id,
            "status": "succeeded",
            "video_url": candidate_url,
            **({"provider": provider_name} if provider_name else {}),
            **({"model": model_name} if model_name else {}),
        }

    if not api_query_id:
        row.status = "video_failed"
        set_video_failure(
            row,
            code="provider_missing_output",
            message="视频接口未返回任务 ID 或视频地址",
            details={
                **({"provider": provider_name} if provider_name else {}),
                **({"model": model_name} if model_name else {}),
            },
        )
        clear_video_task_owner(row)
        await db.commit()
        raise RuntimeError("视频接口未返回任务 ID，无法开始轮询")

    if production_run is not None:
        await db.refresh(
            production_run,
            attribute_names=[
                "output_summary", "total_count", "completed_count",
                "failed_count", "status",
            ],
        )
        if production_run.status in {
            "cancelled", "succeeded", "failed", "partial", "interrupted",
        }:
            assign_video_task_owner(
                row,
                api_task_id=api_query_id,
                provider=provider,
                run_id=production_run.id,
            )
            await db.commit()
            schedule_video_poll(snapshot.id, api_query_id, provider)
            return {
                "storyboard_id": snapshot.id,
                "api_task_id": api_task_id,
                **({"api_video_id": api_video_id} if api_video_id else {}),
                "status": "submitted",
                "cancelled": production_run.status == "cancelled",
            }
        summary = dict(production_run.output_summary or {})
        items = [
            item for item in (summary.get("items") or [])
            if isinstance(item, dict) and item.get("storyboard_id") != snapshot.id
        ]
        items.append({
            "storyboard_id": snapshot.id,
            "shot_number": snapshot.shot_number,
            "api_task_id": api_task_id,
            **({"api_video_id": api_video_id} if api_video_id else {}),
            **({"provider": provider_name} if provider_name else {}),
            **({"model": model_name} if model_name else {}),
            "status": "submitted",
        })
        summary["items"] = items
        if provider_name:
            summary["video_provider"] = provider_name
        if model_name:
            summary["video_model"] = model_name
        summary.setdefault("submissions_complete", True)
        expected = max(int(production_run.total_count or 0), len(items))
        production_run.output_summary = recount_video_clip_summary(
            summary, expected_target_count=expected
        )
        production_run.total_count = expected

    if force:
        row.video_url = None
    row.status = "video_pending"
    clear_video_failure(row, clear_candidate=False)
    assign_video_task_owner(
        row,
        api_task_id=api_query_id,
        provider=provider,
        run_id=production_run.id if production_run else None,
    )
    await db.commit()
    schedule_video_poll(snapshot.id, api_query_id, provider)
    return {
        "storyboard_id": snapshot.id,
        "api_task_id": api_task_id,
        **({"api_video_id": api_video_id} if api_video_id else {}),
        **({"provider": provider_name} if provider_name else {}),
        **({"model": model_name} if model_name else {}),
        "status": "submitted",
    }
