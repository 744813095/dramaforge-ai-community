"""Production run persistence, artifact versioning, and five-stage state aggregation."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.comic_production import ComicProductionArtifact, ComicProductionRun
from ...models.project import Episode
from ...models.storyboard import Storyboard

STAGES = ("script", "storyboard", "images", "clips", "compose")
DOWNSTREAM = {
    "script": ("storyboard", "images", "clips", "compose"),
    "storyboard": ("images", "clips", "compose"),
    "images": ("clips", "compose"),
    "clips": ("compose",),
    "compose": (),
}
TERMINAL = {"partial", "succeeded", "failed", "cancelled", "interrupted"}


async def create_run(
    db: AsyncSession,
    episode_id: int,
    stage: str,
    *,
    mode: Optional[str] = None,
    scope: str = "missing",
    shot_numbers: Optional[list[int]] = None,
    parameters: Optional[dict] = None,
) -> ComicProductionRun:
    run = ComicProductionRun(
        id=str(uuid4()), episode_id=episode_id, stage=stage, mode=mode,
        scope=scope, shot_numbers=shot_numbers or [], parameters=parameters or {},
        status="queued", progress=0, log_events=[],
    )
    db.add(run)
    await db.flush()
    return run


async def update_run(db: AsyncSession, run: ComicProductionRun, **changes: Any) -> ComicProductionRun:
    for key, value in changes.items():
        setattr(run, key, value)
    if run.status == "running" and run.started_at is None:
        run.started_at = datetime.utcnow()
    if run.status in TERMINAL and run.completed_at is None:
        run.completed_at = datetime.utcnow()
    await db.flush()
    return run


async def append_run_log(db: AsyncSession, run: ComicProductionRun, level: str, message: str, **context: Any) -> None:
    events = list(run.log_events or [])
    events.append({"at": datetime.utcnow().isoformat(), "level": level, "message": message, **context})
    run.log_events = events[-300:]
    await db.flush()


async def record_current_artifact(
    db: AsyncSession,
    episode_id: int,
    run_id: str,
    stage: str,
    kind: str,
    *,
    storyboard_id: Optional[int] = None,
    shot_number: Optional[int] = None,
    url: Optional[str] = None,
    metadata: Optional[dict] = None,
    canonical_kind: Optional[str] = None,
    expected_media_token: Optional[int] = None,
) -> ComicProductionArtifact:
    """Record the current run-projection artifact for a comic stage.

    P0-C adapter (§3.1 / §5.5): the canonical current/stale/freshness state lives
    in :mod:`app.services.media_artifact`; this table is only a comic-run/UI
    projection. When ``canonical_kind`` + ``expected_media_token`` are supplied
    for a storyboard, the write is gated on ``require_current_artifact`` so a
    stale/forked canonical pointer fails closed (409) instead of letting the two
    stores diverge.
    """
    if canonical_kind is not None and storyboard_id is not None:
        from ..media_artifact import require_current_artifact

        await require_current_artifact(
            db,
            canonical_kind,
            storyboard_id=storyboard_id,
            expected_token=expected_media_token,
        )
    stmt = select(ComicProductionArtifact).where(
        ComicProductionArtifact.episode_id == episode_id,
        ComicProductionArtifact.stage == stage,
        ComicProductionArtifact.shot_number == shot_number,
        ComicProductionArtifact.is_current.is_(True),
    )
    if stage != "clips":
        stmt = stmt.where(ComicProductionArtifact.kind == kind)
    for previous in (await db.execute(stmt)).scalars().all():
        previous.is_current = False
    artifact = ComicProductionArtifact(
        episode_id=episode_id, run_id=run_id, stage=stage, kind=kind,
        storyboard_id=storyboard_id, shot_number=shot_number, url=url,
        metadata_json=metadata or {}, is_current=True, is_stale=False,
    )
    db.add(artifact)
    await db.flush()
    return artifact


async def mark_downstream_stale(
    db: AsyncSession,
    episode_id: int,
    upstream_stage: str,
    *,
    shot_numbers: Optional[list[int]] = None,
    reason: str,
) -> None:
    downstream = DOWNSTREAM.get(upstream_stage, ())
    if not downstream:
        return
    artifacts = (await db.execute(select(ComicProductionArtifact).where(
        ComicProductionArtifact.episode_id == episode_id,
        ComicProductionArtifact.stage.in_(downstream),
        ComicProductionArtifact.is_current.is_(True),
    ))).scalars().all()
    selected = set(shot_numbers or [])
    for artifact in artifacts:
        if artifact.stage == "clips" and selected and artifact.shot_number not in selected:
            continue
        artifact.is_stale = True
        artifact.stale_reason = reason
    if "compose" in downstream:
        storyboards = (await db.execute(select(Storyboard).where(
            Storyboard.episode_id == episode_id,
            Storyboard.composed_video_url.is_not(None),
        ))).scalars().all()
        for storyboard in storyboards:
            storyboard.composed_video_url = None
    await db.flush()


def serialize_run(run: ComicProductionRun) -> dict:
    return {
        "id": run.id, "episode_id": run.episode_id, "stage": run.stage,
        "mode": run.mode, "status": run.status, "scope": run.scope,
        "shot_numbers": run.shot_numbers or [], "total_count": run.total_count,
        "completed_count": run.completed_count, "failed_count": run.failed_count,
        "current_item": run.current_item, "progress": run.progress,
        "output_summary": run.output_summary, "error_code": run.error_code,
        "error_message": run.error_message, "error_detail": run.error_detail,
        "error_context": run.error_context or {}, "log_events": run.log_events or [],
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


async def build_episode_production_state(db: AsyncSession, episode_id: int) -> dict:
    episode = await db.get(Episode, episode_id)
    if not episode:
        raise ValueError("集不存在")
    storyboards = list((await db.execute(
        select(Storyboard).where(Storyboard.episode_id == episode_id).order_by(Storyboard.shot_number)
    )).scalars().all())
    runs = list((await db.execute(
        select(ComicProductionRun).where(ComicProductionRun.episode_id == episode_id)
        .order_by(ComicProductionRun.created_at.desc())
    )).scalars().all())
    artifacts = list((await db.execute(select(ComicProductionArtifact).where(
        ComicProductionArtifact.episode_id == episode_id,
        ComicProductionArtifact.is_current.is_(True),
    ))).scalars().all())
    stale_by_stage = {
        stage: next((artifact for artifact in artifacts if artifact.stage == stage and artifact.is_stale), None)
        for stage in STAGES
    }
    latest = {stage: next((run for run in runs if run.stage == stage), None) for stage in STAGES}
    total = len(storyboards)
    image_count = sum(bool(sb.first_frame_image) and sb.status != "image_stale" for sb in storyboards)
    clip_count = sum(bool(sb.video_url) and sb.status != "image_stale" for sb in storyboards)
    final_url = next((sb.composed_video_url for sb in storyboards if sb.composed_video_url), None)

    counts = {
        "script": (1 if episode.script_content else 0, 1),
        "storyboard": (total, total or 1),
        "images": (image_count, total),
        "clips": (clip_count, total),
        "compose": (1 if final_url else 0, 1),
    }
    stages: dict[str, dict] = {}
    for stage in STAGES:
        completed, stage_total = counts[stage]
        run = latest[stage]
        if stale_by_stage[stage]:
            status = "stale"
        elif run and run.status in {"queued", "running", "failed", "partial", "interrupted"}:
            status = run.status
        elif completed and completed == stage_total:
            status = "succeeded"
        elif completed:
            status = "partial"
        elif stage == "script":
            status = "ready"
        elif stage == "storyboard" and episode.script_content:
            status = "ready"
        elif stage == "images" and total:
            status = "ready"
        elif stage == "clips" and image_count:
            status = "ready"
        else:
            status = "waiting"
        stages[stage] = {
            "stage": stage, "status": status, "completed_count": completed,
            "total_count": stage_total, "missing_count": max(0, stage_total - completed),
            "failed_count": run.failed_count if run else 0,
            "stale_reason": stale_by_stage[stage].stale_reason if stale_by_stage[stage] else None,
            "latest_run": serialize_run(run) if run else None,
        }
    active = next((run for run in runs if run.status in {"queued", "running"}), None)
    return {
        "episode_id": episode_id, "stages": stages,
        "active_run": serialize_run(active) if active else None,
        "shots": [{
            "storyboard_id": sb.id, "shot_number": sb.shot_number,
            "image_url": sb.first_frame_image, "video_url": sb.video_url,
            "status": sb.status, "duration": sb.duration,
        } for sb in storyboards],
        "final_video_url": final_url,
    }
