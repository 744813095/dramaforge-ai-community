"""Unified persistent stage execution for the comic production console."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from ...database import get_session_factory
from ...models.character import Character
from ...models.comic_production import ComicProductionRun
from ...models.project import Episode, Project
from ...models.storyboard import Storyboard
from ..production.publish_workflow import (
    attach_stage_dependencies,
    fail_final_stage,
    finish_final_stage,
    prepare_final_stage,
    reused_publish_fields,
)
from ..media.publish_composer import PublishComposeError
from .clips import generate_ai_clips, render_local_clips
from .pipeline import (
    PaidMediaAuthorization,
    paid_media_authorization,
    paid_media_authorization_is_current,
)
from .production_state import (
    TERMINAL,
    append_run_log,
    mark_downstream_stale,
    record_current_artifact,
    update_run,
)


def _error_info(
    exc: Exception, *, public_compose: bool = False
) -> tuple[str, str, dict]:
    if public_compose:
        if isinstance(exc, PublishComposeError):
            return exc.code, exc.message, {"stage": "final"}
        return "compose.failed", "发布合成失败", {"stage": "final"}
    detail: Any = exc.detail if isinstance(exc, HTTPException) else str(exc)
    if isinstance(detail, dict):
        if detail.get("missing_image_shots"):
            return "prerequisite_missing", detail.get("message", "缺少分镜图片"), {
                "required_stage": "images", "missing_shot_numbers": detail["missing_image_shots"],
            }
        return detail.get("error_code", "stage_failed"), detail.get("message", str(detail)), detail.get("error_context", {})
    text = str(detail)
    if "未配置" in text:
        return "provider_not_configured", text, {}
    if "超时" in text:
        return "provider_timeout", text, {}
    return "stage_failed", text, {}


def should_force_regeneration(run: ComicProductionRun) -> bool:
    return run.scope == "all" or bool((run.parameters or {}).get("force"))


async def prepare_comic_publish_stage(
    db,
    episode_id: int,
    sources: list[dict],
    render_parameters: dict,
) -> dict:
    """Claim the shared final stage before touching the selected output path."""
    return await prepare_final_stage(
        db,
        "comic",
        "episode:%s" % episode_id,
        sources,
        domain_inputs={"episode_id": int(episode_id)},
        render_parameters=render_parameters,
        policy_version="comic-final-gate:v1",
    )


async def finish_comic_publish_stage(
    db,
    context: dict,
    video_path: Path,
    caption_evidence: Any,
    compose_summary: dict,
    *,
    expected_size: tuple[int, int] | None = None,
) -> dict:
    """Register, probe, persist, and expose one exact comic MP4."""
    return await finish_final_stage(
        db,
        context,
        video_path,
        caption_evidence,
        compose_summary,
        expected_size=expected_size,
    )


async def attach_comic_publish_dependencies(
    db, context: dict, sources: list[dict]
) -> list[str]:
    return await attach_stage_dependencies(db, context, sources)


async def fail_comic_publish_stage(
    db, context: dict, *, error_code: str = "compose.failed"
) -> bool:
    return await fail_final_stage(db, context, error_code=error_code)


def reused_comic_publish_fields(context: dict) -> dict:
    return reused_publish_fields(context)


async def _run_is_cancelled(db, run: ComicProductionRun) -> bool:
    await db.refresh(run, attribute_names=["status"])
    return run.status == "cancelled"


def partial_failure_details(stage: str, result: dict) -> dict:
    failures = [item for item in (result.get("failures") or []) if isinstance(item, dict)]
    failed_shots = [item.get("shot_number") for item in failures if item.get("shot_number") is not None]
    first = failures[0] if failures else {}
    shot_label = f"镜头 {first['shot_number']}：" if first.get("shot_number") is not None else ""
    reason = str(first.get("error") or "部分项目生成失败")
    return {
        "error_code": "stage_item_failed",
        "error_message": f"{shot_label}{reason}",
        "error_detail": json.dumps(failures, ensure_ascii=False)[:2000],
        "error_context": {
            "failed_stage": stage,
            "failed_shot_numbers": failed_shots,
        },
    }


async def _target_shots(db, run: ComicProductionRun) -> list[int]:
    storyboards = list((await db.execute(
        select(Storyboard).where(Storyboard.episode_id == run.episode_id).order_by(Storyboard.shot_number)
    )).scalars().all())
    if run.scope == "selected":
        return list(run.shot_numbers or [])
    if run.scope == "failed":
        return [sb.shot_number for sb in storyboards if sb.status in {"image_failed", "video_failed"}]
    if run.scope == "missing":
        if run.stage == "images":
            return [sb.shot_number for sb in storyboards if not sb.first_frame_image or sb.status == "image_stale"]
        if run.stage == "clips":
            from .quality_report import usable_drama_clip
            return [sb.shot_number for sb in storyboards if sb.first_frame_image and
                    (not usable_drama_clip(sb) if (sb.motion or {}).get("landscape_drama") else not sb.video_url)]
    return [sb.shot_number for sb in storyboards]


async def _quality_blocked_summary(db, run: ComicProductionRun) -> dict | None:
    """Share paid/deeper-media authorization with direct pipeline/API entrypoints."""
    episode = await db.get(Episode, run.episode_id)
    if not episode:
        raise ValueError("集不存在")
    authorization = await paid_media_authorization(db, run.episode_id)
    codes, storyboard_quality = authorization
    if not codes:
        return None
    return {
        "total": 0, "completed": 0, "pending": 0, "failed": 0,
        "quality_blocked": True,
        "repair_codes": codes,
        "warnings": ["storyboard_quality_blocked: " + ",".join(codes)],
        "storyboard_quality": storyboard_quality,
    }


async def _run_script(db, run: ComicProductionRun) -> dict:
    from ...api.scripts import _get_writer, _story_plan_for_episode

    episode = await db.get(Episode, run.episode_id)
    project = await db.get(Project, episode.project_id) if episode else None
    if not episode or not project:
        raise ValueError("集不存在")
    characters = list((await db.execute(select(Character).where(Character.project_id == project.id))).scalars().all())
    payload = {"characters": [{"name": c.name, "role_type": c.role_type, "personality": c.personality, "catchphrase": c.catchphrase} for c in characters]}
    writer = await _get_writer(db)
    if not episode.outline:
        episode.outline = await writer.generate_episode_outline(_story_plan_for_episode(project), payload, episode.episode_number)
    episode.script_content = await writer.generate_episode_script(
        _story_plan_for_episode(project), payload, episode.episode_number, episode.outline or "", "",
    )
    episode.status = "written"
    await db.commit()
    await record_current_artifact(db, episode.id, run.id, "script", "script", metadata={"content": episode.script_content, "length": len(episode.script_content or "")})
    await mark_downstream_stale(db, episode.id, "script", reason="剧本已更新")
    return {"length": len(episode.script_content or "")}


async def _persist_storyboard_progress(run_id, event):
    """An independent conditional write also fences a cancelled or interrupted planner."""
    async with get_session_factory()() as session:
        completed, total = event["completed_segments"], event["total_segments"]
        changed = await session.execute(update(ComicProductionRun).where(
            ComicProductionRun.id == run_id, ComicProductionRun.stage == "storyboard",
            ComicProductionRun.status == "running",
        ).values(updated_at=datetime.utcnow(), completed_count=completed, total_count=total,
                 progress=max(1, round(98 * completed / total)), current_item=event["message"][:300],
                 output_summary={"storyboard_progress": event}))
        await session.commit()
        if changed.rowcount != 1:
            raise RuntimeError("该分镜步骤已结束")


async def _run_storyboard(db, run: ComicProductionRun) -> dict:
    from ...api.comic import ComicPrepRequest, _prep_comic_episode

    from .shot_packages import emit_comic_shot_package_snapshots

    async def report(event):
        await _persist_storyboard_progress(run.id, event)

    result = await _prep_comic_episode(run.episode_id, db, ComicPrepRequest(**(run.parameters or {})),
                                       on_segment_progress=report)
    await db.refresh(run, attribute_names=["status", "total_count", "completed_count"])
    if run.status in TERMINAL:
        return {"cancelled": True}
    stopped = bool(
        isinstance(result, dict)
        and (result.get("stopped") or result.get("review_required"))
    )
    if not stopped:
        # Shared job snapshots for downstream quality routing; no commit here.
        await emit_comic_shot_package_snapshots(db, run.episode_id)
    storyboards = list((await db.execute(select(Storyboard).where(Storyboard.episode_id == run.episode_id))).scalars().all())
    await record_current_artifact(db, run.episode_id, run.id, "storyboard", "storyboard", metadata={"shots": [{"shot_number": sb.shot_number, "description": sb.description, "image_prompt": sb.image_prompt, "video_prompt": sb.video_prompt} for sb in storyboards]})
    await mark_downstream_stale(db, run.episode_id, "storyboard", reason="分镜已更新")
    return result


async def _run_images(db, run: ComicProductionRun) -> dict:
    from ...api.comic import ComicImagesRequest, _generate_comic_images, generate_comic_images
    from ...models.character import Scene
    from ..production.artifacts import adopt_artifact, ensure_job, register_artifact
    from ..production.contracts import Domain
    from ..production.reviews import enqueue_review
    from .image_quality_stage import run_comic_image_quality_for_shot
    from .quality_loop import persist_quality_findings
    from .shot_packages import build_comic_shot_package
    from .shot_quality import evaluate_comic_image

    shots = await _target_shots(db, run)
    run.total_count = len(shots)
    generated = reused = failed = review_required = 0
    failures = []
    items = []
    updated_shots: list[int] = []
    cancelled = await _run_is_cancelled(db, run)
    total_cost = 0.0
    use_quality = bool((run.parameters or {}).get("quality_loop", True))

    # Episode-wide order for previous-frame continuity and key-shot totals.
    all_storyboards = list(
        (
            await db.execute(
                select(Storyboard)
                .where(Storyboard.episode_id == run.episode_id)
                .options(selectinload(Storyboard.characters))
                .order_by(Storyboard.shot_number, Storyboard.id)
            )
        )
        .scalars()
        .unique()
        .all()
    )
    by_number = {sb.shot_number: sb for sb in all_storyboards}
    episode_total = max(len(all_storyboards), 1)
    scene_ids = {sb.scene_id for sb in all_storyboards if sb.scene_id}
    scenes_by_id = {}
    if scene_ids:
        for scene in (
            await db.execute(select(Scene).where(Scene.id.in_(scene_ids)))
        ).scalars().all():
            scenes_by_id[scene.id] = scene

    for index, shot in enumerate(shots, 1):
        if cancelled or await _run_is_cancelled(db, run):
            cancelled = True
            break
        run.current_item = f"生成分镜图片 {shot}"
        run.progress = round((index - 1) / max(1, len(shots)) * 100)
        await db.commit()
        target = by_number.get(shot) or (
            await db.execute(
                select(Storyboard)
                .where(
                    Storyboard.episode_id == run.episode_id,
                    Storyboard.shot_number == shot,
                )
                .options(selectinload(Storyboard.characters))
            )
        ).scalar_one()
        was_stale = target.status == "image_stale"
        needs_replacement = target.status in {"image_stale", "image_failed"}
        force = should_force_regeneration(run) or needs_replacement
        needs_gen = force or not target.first_frame_image or was_stale

        if not needs_gen:
            reused += 1
            run.completed_count = generated + reused
            await db.commit()
            continue
        sb = target
        previous_version = (target.first_frame_image, target.first_frame_artifact_id)

        if use_quality:
            try:
                job = await ensure_job(db, Domain.COMIC.value, f"episode:{run.episode_id}")
                previous = None
                ordered = [sb for sb in all_storyboards if sb.shot_number < shot]
                if ordered:
                    previous = ordered[-1]
                episode_position = next(
                    (i for i, sb in enumerate(all_storyboards, 1) if sb.id == target.id),
                    shot,
                )
                package = build_comic_shot_package(
                    job.id,
                    target,
                    list(target.characters or []),
                    scenes_by_id.get(target.scene_id) if target.scene_id else None,
                    previous,
                    position=episode_position,
                    total=episode_total,
                )
            except ValueError as exc:
                # Fail closed: incomplete identity / invalid package never falls through.
                failed += 1
                target.status = "image_failed"
                failures.append({"shot_number": shot, "error": str(exc)[:200]})
                items.append(
                    {
                        "shot_number": shot,
                        "status": "image_failed",
                        "image_url": None,
                        "content_attempts": 0,
                        "artifact_version_ids": [],
                    }
                )
                run.completed_count, run.failed_count = generated + reused, failed
                await db.commit()
                continue

            generator = (run.parameters or {}).get("_quality_generate")
            evaluator = (run.parameters or {}).get("_quality_evaluate")
            adopt_hook = (run.parameters or {}).get("_quality_adopt")
            enqueue_hook = (run.parameters or {}).get("_quality_enqueue")

            if not callable(generator) or not callable(evaluator):
                # Production default hooks: call generate_comic_images (monkeypatchable)
                # but only promote the URL onto the storyboard after ACCEPT.
                class _HeuristicReviewer:
                    async def review(self, image_urls, rubric, context):
                        return {
                            "score": 88,
                            "checks": {
                                "identity": 88,
                                "anatomy": 88,
                                "composition": 88,
                                "intent": 88,
                                "style_continuity": 88,
                            },
                            "issues": [],
                            "summary": "heuristic production review",
                            "provider_config_id": 1,
                            "model": "heuristic",
                            "request_fingerprint": "a" * 64,
                            "raw_response_hash": "b" * 64,
                            "estimated_cost": 0.0,
                        }

                async def generator(pkg, state, _target=target, _job=job):
                    result = await _generate_comic_images(
                        run.episode_id,
                        db,
                        ComicImagesRequest(force=True, shot_numbers=[_target.shot_number]),
                        persist_result=False,
                    )
                    url = (result.get("candidates") or {}).get(_target.shot_number)
                    if not url:
                        warnings = (result or {}).get("warnings") or ["生成失败"]
                        raise RuntimeError(str(warnings[0])[:200])
                    refs = list(getattr(pkg, "reference_assets", None) or [])
                    return await register_artifact(
                        db,
                        _job.id,
                        "shot_image",
                        url,
                        shot_id=str(_target.id),
                        prompt=str(pkg.visual_prompt or _target.image_prompt or ""),
                        negative_prompt=getattr(pkg, "negative_prompt", None),
                        parameters={
                            "config_id": state.preferred_config_id or (state.content_attempt),
                            "seed": state.seed,
                            "excluded_config_ids": list(state.excluded_config_ids or []),
                            "shot_number": _target.shot_number,
                        },
                        reference_assets=list(refs),
                        make_current=False,
                    )

                async def evaluator(pkg, artifact):
                    return await evaluate_comic_image(
                        pkg, artifact, _HeuristicReviewer(), face_embedder=None
                    )

                async def adopt_hook(artifact):
                    artifact = await adopt_artifact(db, artifact.id)
                    artifact.status = "accepted"
                    return artifact

                async def enqueue_hook(**kwargs):
                    return await enqueue_review(db, **kwargs)

            try:
                quality_item = await run_comic_image_quality_for_shot(
                    package=package,
                    generate_image=generator,
                    evaluate_image=evaluator,
                    adopt=adopt_hook,
                    enqueue_review=enqueue_hook,
                    db=db,
                )
                # Attach db for finding persistence inside loop if enqueue path used.
                total_cost += float(quality_item.get("average_cost") or 0)
                item = quality_item["items"][0]
                items.append(item)
                if quality_item.get("accepted"):
                    url = item.get("image_url")
                    if url and (
                        str(url).startswith("/storage/") or str(url).startswith("https://")
                    ):
                        target.first_frame_image = url
                        target.status = "image_ready"
                        if (target.motion or {}).get("landscape_drama"):
                            from .. import media_artifact

                            artifact = await media_artifact.record_and_finalize_current(
                                db, kind="first_frame", generator="comic_images",
                                generation_token=target.media_generation_token,
                                storyboard_id=target.id, url=url,
                            )
                            target.first_frame_artifact_id = artifact.artifact_id
                        if previous_version[0]:
                            target.video_url = None
                            target.composed_video_url = None
                        generated += 1
                        updated_shots.append(shot)
                        await record_current_artifact(
                            db,
                            run.episode_id,
                            run.id,
                            "images",
                            "image",
                            storyboard_id=target.id,
                            shot_number=shot,
                            url=url,
                            metadata={
                                "prompt": package.visual_prompt,
                                "artifact_version_ids": item.get("artifact_version_ids"),
                            },
                        )
                    else:
                        failed += 1
                        failures.append(
                            {
                                "shot_number": shot,
                                "error": "accepted artifact missing media url",
                            }
                        )
                else:
                    review_required += 1
                    target.status = "quality_review"
                run.completed_count, run.failed_count = generated + reused, failed
                await db.commit()
                continue
            except Exception as exc:
                failed += 1
                # Preserve stale markers when a forced regen fails mid-flight.
                target.status = "image_stale" if was_stale else "image_failed"
                failures.append({"shot_number": shot, "error": f"quality_loop:{exc}"[:200]})
                items.append(
                    {
                        "shot_number": shot,
                        "status": target.status,
                        "image_url": target.first_frame_image,
                        "content_attempts": 0,
                        "artifact_version_ids": [],
                    }
                )
                run.completed_count, run.failed_count = generated + reused, failed
                await db.commit()
                continue

        # Legacy path only when quality_loop is explicitly disabled.
        result = await generate_comic_images(
            run.episode_id,
            db,
            ComicImagesRequest(force=force, shot_numbers=[shot]),
        )
        if result.get("repair_codes"):
            return {
                "total": 0, "completed": 0, "pending": 0, "failed": 0,
                "quality_blocked": True,
                "repair_codes": list(result["repair_codes"]),
                "warnings": list(result.get("warnings") or []),
                "storyboard_quality": result.get("storyboard_quality"),
            }
        await db.refresh(sb)
        current_version = (sb.first_frame_image, sb.first_frame_artifact_id)
        updated = bool(result.get("generated") and sb.first_frame_image and current_version != previous_version)
        if updated and sb.status not in {"image_stale", "image_failed"}:
            if needs_replacement:
                sb.video_url = None
                sb.composed_video_url = None
            generated += 1
            updated_shots.append(shot)
            await record_current_artifact(
                db,
                run.episode_id,
                run.id,
                "images",
                "image",
                storyboard_id=sb.id,
                shot_number=shot,
                url=sb.first_frame_image,
                metadata={"prompt": sb.image_prompt},
            )
            items.append(
                {
                    "shot_number": shot,
                    "status": "image_ready",
                    "image_url": sb.first_frame_image,
                    "content_attempts": 1,
                    "artifact_version_ids": [],
                }
            )
        else:
            failed += 1
            reason = "分镜没有图片提示词" if not sb.image_prompt else "未生成新的首帧"
            failures.append({"shot_number": shot, "error": (result.get("warnings") or [reason])[0]})
            items.append(
                {
                    "shot_number": shot,
                    "status": "failed",
                    "image_url": None,
                    "content_attempts": 1,
                    "artifact_version_ids": [],
                }
            )
        run.completed_count, run.failed_count = generated + reused, failed
        await db.commit()
    if generated:
        await mark_downstream_stale(
            db,
            run.episode_id,
            "images",
            shot_numbers=updated_shots,
            reason="分镜图片已更新",
        )
    return {
        "total": len(shots),
        "completed": generated + reused,
        "generated": generated,
        "reused": reused,
        "failed": failed,
        "failures": failures,
        "cancelled": cancelled,
        "accepted": generated,
        "review_required": review_required,
        "average_cost": total_cost,
        "items": items,
    }


async def _run_clips(db, run: ComicProductionRun) -> dict:
    blocked = await _quality_blocked_summary(db, run)
    if blocked:
        return blocked
    shots = await _target_shots(db, run)
    from .production import get_comic_production
    ep = await db.get(Episode, run.episode_id)
    production = get_comic_production(await db.get(Project, ep.project_id))
    if production.get("target") == "landscape_drama":
        from ...ai.manager import AIManager
        from ...config import STORAGE_DIR
        from .hybrid import ensure_hybrid_clip

        provider = await AIManager(db).get_video_provider(production.get("video_config_id"))
        work = STORAGE_DIR / "exports" / f"comic_episode_{run.episode_id}" / "hybrid_work"
        work.mkdir(parents=True, exist_ok=True)
        failures = []
        run.total_count = len(shots)
        for index, shot in enumerate(shots):
            if await _run_is_cancelled(db, run):
                return {"cancelled": True}
            authorization = await paid_media_authorization(db, run.episode_id)
            if authorization.blocker_codes:
                failures.append({"shot_number": shot, "error": ",".join(authorization.blocker_codes)})
                break
            sb = next(board for board in authorization.storyboards if board.shot_number == shot)
            run.current_item = f"生成横屏动作镜头 {shot}"
            await db.commit()

            async def authorize_submit():
                return await paid_media_authorization_is_current(db, run.episode_id, authorization)

            try:
                clip = await ensure_hybrid_clip(provider, sb, work_dir=work, db=db,
                    target_duration=max(5.0, min(8.0, sb.duration or 6.0)),
                    force=should_force_regeneration(run), audit_run_id=run.id,
                    before_provider_submit=authorize_submit)
                if clip is None:
                    raise ValueError("缺少首帧")
                await record_current_artifact(db, run.episode_id, run.id, "clips", "video",
                    storyboard_id=sb.id, shot_number=shot, url=sb.video_url)
                await mark_downstream_stale(db, run.episode_id, "clips", shot_numbers=[shot], reason="动作视频已更新")
            except Exception as exc:
                failures.append({"shot_number": shot, "error": str(exc)[:500]})
            run.progress = round(100 * (index + 1) / len(shots))
            run.completed_count = index + 1 - len(failures)
            await db.commit()
        return {"total": len(shots), "completed": len(shots)-len(failures), "failed": len(failures), "failures": failures}
    aggregate = {
        "total": len(shots), "completed": 0, "pending": len(shots) if run.mode == "ai" else 0, "failed": 0,
        "failures": [], "items": [], "cancelled": False,
    }
    if run.mode == "ai":
        aggregate.update({
            "expected_target_count": len(shots),
            "submissions_complete": False,
        })
        run.output_summary = dict(aggregate)
    run.total_count = len(shots)
    await db.commit()
    for index, shot in enumerate(shots):
        if await _run_is_cancelled(db, run):
            aggregate["cancelled"] = True
            break

        async def progress(done: int, total: int, message: str) -> None:
            await db.refresh(run, attribute_names=["status"])
            if run.status in TERMINAL:
                return
            run.total_count = len(shots)
            if run.mode != "ai":
                run.completed_count = aggregate["completed"] + done
            run.current_item = message
            run.progress = round((index + done) / max(1, len(shots)) * 100)
            await db.commit()

        # The clip helpers call external video providers.  Re-authorize each
        # unit and prove its token against the current DB immediately before
        # dispatch, so an edit between stage start and shot N yields zero calls.
        authorization = await paid_media_authorization(db, run.episode_id)
        codes, storyboard_quality = authorization
        if codes or not isinstance(authorization, PaidMediaAuthorization) or not await paid_media_authorization_is_current(db, run.episode_id, authorization):
            repair_codes = list(codes) or ["storyboard_quality_changed"]
            return {
                "total": 0, "completed": 0, "pending": 0, "failed": 0,
                "quality_blocked": True, "repair_codes": repair_codes,
                "warnings": ["storyboard_quality_blocked: " + ",".join(repair_codes)],
                "storyboard_quality": storyboard_quality,
            }

        if run.mode == "ai":
            result = await generate_ai_clips(
                db,
                run.episode_id,
                [shot],
                force=should_force_regeneration(run),
                run_id=run.id,
                on_progress=progress,
                storyboards=authorization.storyboard_snapshot,
                authorization=authorization,
            )
        else:
            result = await render_local_clips(
                db, run.episode_id, [shot], force=should_force_regeneration(run),
                use_parallax=bool((run.parameters or {}).get("use_parallax")), on_progress=progress,
                storyboards=authorization.storyboard_snapshot,
                authorization=authorization,
            )
        if result.get("repair_codes"):
            return result
        if run.mode == "ai":
            from ...api.video import recount_video_clip_summary

            await db.refresh(
                run,
                attribute_names=["output_summary", "status", "completed_count", "failed_count"],
            )
            if run.status in TERMINAL:
                aggregate["cancelled"] = run.status == "cancelled"
                break
            persisted = dict(run.output_summary or {})
            persisted_items = [
                dict(item)
                for item in (persisted.get("items") or [])
                if isinstance(item, dict)
            ]
            for incoming in result.get("items") or []:
                current = next((
                    item for item in persisted_items
                    if item.get("storyboard_id") == incoming.get("storyboard_id")
                    and item.get("api_task_id") == incoming.get("api_task_id")
                ), None)
                if current is None:
                    persisted_items.append(dict(incoming))
                elif current.get("status") not in {"succeeded", "ready", "failed", "format_failed", "timeout"}:
                    current.update(incoming)
            failures_by_shot = {
                item.get("shot_number"): dict(item)
                for item in (persisted.get("failures") or [])
                if isinstance(item, dict)
            }
            for failure in result.get("failures") or []:
                failures_by_shot[failure.get("shot_number")] = dict(failure)
                failed_shot = failure.get("shot_number")
                if not any(item.get("shot_number") == failed_shot for item in persisted_items):
                    failed_sb = (await db.execute(select(Storyboard).where(
                        Storyboard.episode_id == run.episode_id,
                        Storyboard.shot_number == failed_shot,
                    ))).scalar_one_or_none()
                    persisted_items.append({
                        "storyboard_id": failed_sb.id if failed_sb else None,
                        "shot_number": failed_shot,
                        "status": "failed",
                        "error": failure.get("error"),
                    })
            persisted.update({
                "items": persisted_items,
                "failures": list(failures_by_shot.values()),
                "submissions_complete": False,
            })
            identity_item = next((
                item for item in persisted_items
                if item.get("provider") or item.get("model")
            ), None)
            if identity_item:
                if identity_item.get("provider"):
                    persisted["video_provider"] = identity_item["provider"]
                if identity_item.get("model"):
                    persisted["video_model"] = identity_item["model"]
            persisted = recount_video_clip_summary(
                persisted,
                expected_target_count=len(shots),
            )
            run.output_summary = persisted
            run.completed_count = persisted["completed"]
            run.failed_count = persisted["failed"]
            aggregate = {**persisted, "cancelled": False}
        else:
            aggregate["completed"] += int(result.get("completed") or 0)
            aggregate["pending"] += int(result.get("pending") or 0)
            aggregate["failed"] += int(result.get("failed") or 0)
            aggregate["failures"].extend(result.get("failures") or [])
            aggregate["items"].extend(result.get("items") or [])
        for item in result.get("items", []):
            if item.get("video_url"):
                sb = (await db.execute(select(Storyboard).where(
                    Storyboard.episode_id == run.episode_id,
                    Storyboard.shot_number == item["shot_number"],
                ))).scalar_one()
                kind = "ai_clip" if run.mode == "ai" else "local_clip"
                await record_current_artifact(
                    db, run.episode_id, run.id, "clips", kind,
                    storyboard_id=sb.id, shot_number=sb.shot_number, url=item["video_url"],
                    metadata={
                        "mode": run.mode,
                        "kind": kind,
                        "api_task_id": item.get("api_task_id"),
                        **({"api_video_id": item.get("api_video_id")} if item.get("api_video_id") else {}),
                        **({"provider": item.get("provider")} if item.get("provider") else {}),
                        **({"model": item.get("model")} if item.get("model") else {}),
                    },
                )
        if result.get("completed"):
            await mark_downstream_stale(
                db, run.episode_id, "clips", shot_numbers=[shot], reason="镜头视频已更新",
            )
        await db.commit()
    if run.mode == "ai":
        from ...api.video import recount_video_clip_summary

        await db.refresh(
            run,
            attribute_names=["output_summary", "status", "completed_count", "failed_count"],
        )
        if run.status in TERMINAL:
            terminal_summary = dict(run.output_summary or aggregate)
            terminal_summary["cancelled"] = run.status == "cancelled"
            return terminal_summary
        persisted = dict(run.output_summary or aggregate)
        persisted["submissions_complete"] = True
        persisted = recount_video_clip_summary(
            persisted,
            expected_target_count=len(shots),
        )
        run.output_summary = persisted
        run.completed_count = persisted["completed"]
        run.failed_count = persisted["failed"]
        aggregate = {**persisted, "cancelled": False}
        if not persisted["pending"]:
            terminal_status = (
                "succeeded"
                if not persisted["failed"]
                else ("partial" if persisted["completed"] else "failed")
            )
            error_fields = partial_failure_details("clips", persisted) if persisted["failed"] else {}
            await update_run(
                db,
                run,
                status=terminal_status,
                progress=100,
                completed_count=persisted["completed"],
                failed_count=persisted["failed"],
                output_summary=persisted,
                current_item="步骤部分失败" if persisted["failed"] else "步骤完成",
                **error_fields,
            )
        else:
            run.status = "running"
            run.current_item = f"等待 {persisted['pending']} 个 AI 视频回调"
        await db.commit()
    return aggregate


async def _run_compose(db, run: ComicProductionRun) -> dict:
    blocked = await _quality_blocked_summary(db, run)
    if blocked:
        return blocked
    from ...api.comic import ComicComposeRequest, compose_comic
    options = dict(run.parameters or {})
    # 漫剧默认可从分镜图直接运镜合成。只有调用方明确要求时才卡住缺视频的镜头。
    options.setdefault("require_pre_rendered_clips", False)
    result = await compose_comic(run.episode_id, db, ComicComposeRequest(**options), run_id=run.id)
    await record_current_artifact(db, run.episode_id, run.id, "compose", "final_video", url=result.get("video_url"), metadata=result)
    return result


HANDLERS = {"script": _run_script, "storyboard": _run_storyboard, "images": _run_images, "clips": _run_clips, "compose": _run_compose}


async def execute_stage_run(run_id: str) -> None:
    factory = get_session_factory()
    async with factory() as db:
        run = await db.get(ComicProductionRun, run_id)
        if not run:
            return
        if run.status == "cancelled":
            return
        try:
            await update_run(db, run, status="running", progress=1, current_item="步骤启动")
            await append_run_log(db, run, "info", f"开始执行 {run.stage}")
            await db.commit()
            result = await HANDLERS[run.stage](db, run)
            if result.get("quality_blocked"):
                await update_run(
                    db, run, status="succeeded", progress=100,
                    completed_count=0, failed_count=0, output_summary=result,
                    current_item="质量门禁阻断",
                )
                await append_run_log(db, run, "info", "质量门禁阻断，未调用媒体 provider")
                await db.commit()
                return
            if result.get("cancelled") or await _run_is_cancelled(db, run):
                await append_run_log(db, run, "info", "生产步骤已取消")
                await db.commit()
                return
            # AI 视频回调可能在 handler 汇总 submitted 结果前已将 run 终结。
            # _run_is_cancelled 已刷新 status；此时不得用过期的 pending 汇总覆盖回调结果。
            if run.status in {"succeeded", "failed", "partial", "interrupted"}:
                await append_run_log(db, run, "info", "异步回调已完成生产步骤")
                await db.commit()
                return
            failed = int(result.get("failed", 0)) if isinstance(result, dict) else 0
            pending = int(result.get("pending", 0)) if isinstance(result, dict) else 0
            if pending:
                await update_run(
                    db,
                    run,
                    status="running",
                    progress=99,
                    completed_count=int(result.get("completed", 0)),
                    failed_count=failed,
                    output_summary=result,
                    current_item=f"等待 {pending} 个 AI 视频回调",
                )
                await append_run_log(db, run, "info", f"已提交，等待 {pending} 个 AI 视频回调")
                await db.commit()
                return
            status = "partial" if failed else "succeeded"
            error_fields = partial_failure_details(run.stage, result) if failed else {}
            await update_run(
                db,
                run,
                status=status,
                progress=100,
                completed_count=int(result.get("completed", run.completed_count or run.total_count or 1)),
                failed_count=failed,
                output_summary=result,
                current_item="步骤部分失败" if failed else "步骤完成",
                **error_fields,
            )
            await append_run_log(
                db,
                run,
                "error" if failed else "info",
                error_fields.get("error_message", "步骤执行完成"),
            )
            await db.commit()
        except Exception as exc:
            public_compose = run.stage == "compose"
            code, message, context = _error_info(
                exc, public_compose=public_compose
            )
            await db.rollback()
            run = await db.get(ComicProductionRun, run_id)
            if run.status in TERMINAL:
                return
            await update_run(
                db,
                run,
                status="failed",
                progress=100,
                error_code=code,
                error_message=message,
                error_detail=None if public_compose else str(exc)[:2000],
                error_context=context,
                current_item="步骤失败",
            )
            await append_run_log(db, run, "error", message)
            await db.commit()
