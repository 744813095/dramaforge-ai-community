"""In-process worker for ``face_embedding`` tasks (revision-bound dual anchors).

HTTP lock/confirm only enqueues; this module claims the lease, extracts ArcFace
vectors (in-process InsightFace or ``.venv-face`` subprocess), writes
``character_face_embeddings``, and aggregates ``face_anchor_status``.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...database import get_session_factory
from ...models.character import Character
from ...models.character_consistency import CharacterFaceEmbedding, CharacterView, TaskLease
from ...models.task import Task
from ..character_guard import cas_update_character_sheet
from .extract import (
    ACTIVE_MODEL,
    aggregate_anchor_status,
    extract_from_view_url,
)

logger = logging.getLogger(__name__)

_TASK_TYPE = "face_embedding"
_LEASE_TTL = timedelta(minutes=30)
_POLL_IDLE_SEC = 2.0
_POLL_BUSY_SEC = 0.2

_worker_task: Optional[asyncio.Task] = None
_stop = False
_wake = asyncio.Event()
_running_jobs: set[int] = set()


def start_face_embedding_worker() -> None:
    global _worker_task, _stop
    if _worker_task and not _worker_task.done():
        return
    _stop = False
    _wake.set()
    _worker_task = asyncio.create_task(_poll_loop(), name="face-embedding-worker")
    logger.info("face_embedding worker started")


async def stop_face_embedding_worker() -> None:
    global _stop, _worker_task
    _stop = True
    _wake.set()
    if _worker_task and not _worker_task.done():
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
    _worker_task = None


def kick_face_embedding_worker() -> None:
    _wake.set()


async def _poll_loop() -> None:
    while not _stop:
        try:
            worked = await process_next_pending_embedding_task()
        except Exception:
            logger.exception("face_embedding poller tick failed")
            worked = False
        if worked:
            await asyncio.sleep(_POLL_BUSY_SEC)
            continue
        try:
            await asyncio.wait_for(_wake.wait(), timeout=_POLL_IDLE_SEC)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


async def process_next_pending_embedding_task() -> bool:
    factory = get_session_factory()
    task_id: Optional[int] = None
    async with factory() as db:
        task = (
            await db.execute(
                select(Task)
                .where(Task.task_type == _TASK_TYPE, Task.status == "pending")
                .order_by(Task.id.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if task is None:
            return False
        if task.id in _running_jobs:
            return False
        task_id = task.id
        _running_jobs.add(task_id)
    try:
        await run_face_embedding_task(task_id)
    finally:
        _running_jobs.discard(task_id)
    return True


async def run_face_embedding_task(task_id: int, *, embedder=None) -> None:
    factory = get_session_factory()
    worker_id = f"face-embed:{uuid.uuid4().hex[:10]}"

    async with factory() as db:
        task = await db.get(Task, task_id)
        if task is None or task.status not in {"pending", "leased", "processing"}:
            return
        payload = dict(task.payload or {})
        character_id = int(payload["character_id"])
        sheet_revision = int(payload["sheet_revision"])
        model = str(payload.get("model") or ACTIVE_MODEL)

        leases = await _claim_leases(db, task, worker_id)
        if not leases:
            await db.commit()
            return

        if model != ACTIVE_MODEL:
            await _finish_stale(db, task, leases, "EMBEDDING_MODEL_CHANGED")
            await db.commit()
            return

        task.status = "processing"
        task.started_at = task.started_at or datetime.utcnow()
        await db.flush()

        char = await db.get(Character, character_id)
        if (
            char is None
            or char.sheet_phase != "confirmed"
            or char.sheet_revision != sheet_revision
        ):
            await _finish_stale(db, task, leases, "EMBEDDING_REVISION_STALE")
            await db.commit()
            return

        anchors = [
            ("front", payload.get("front_view_id"), payload.get("front_asset_sha256")),
            ("face45", payload.get("face45_view_id"), payload.get("face45_asset_sha256")),
        ]
        statuses: list[str] = []
        for _label, view_id, expected_hash in anchors:
            status = await _upsert_anchor(
                db,
                character_id=character_id,
                sheet_revision=sheet_revision,
                view_id=view_id,
                expected_hash=expected_hash,
                model=model,
                embedder=embedder,
            )
            statuses.append(status)

        agg = aggregate_anchor_status(statuses)
        try:
            await cas_update_character_sheet(
                db,
                character_id,
                char.sheet_row_version,
                check_locked=False,
                face_anchor_status=agg,
            )
        except Exception:
            logger.exception(
                "face_embedding task %s could not CAS face_anchor_status=%s",
                task_id,
                agg,
            )

        task.status = "completed"
        task.progress = 100
        task.completed_at = datetime.utcnow()
        task.result = {
            "character_id": character_id,
            "sheet_revision": sheet_revision,
            "anchor_statuses": statuses,
            "face_anchor_status": agg,
            "model": model,
        }
        for lease in leases:
            lease.status = "released"
        await db.commit()
        logger.info(
            "face_embedding task %s done char=%s anchors=%s aggregate=%s",
            task_id,
            character_id,
            statuses,
            agg,
        )


async def _upsert_anchor(
    db: AsyncSession,
    *,
    character_id: int,
    sheet_revision: int,
    view_id: Optional[str],
    expected_hash: Optional[str],
    model: str,
    embedder=None,
) -> str:
    if not view_id:
        return "unavailable"
    view = await db.get(CharacterView, view_id)
    if (
        view is None
        or view.character_id != character_id
        or view.sheet_revision != sheet_revision
        or view.state != "accepted"
        or (expected_hash and view.asset_sha256 and view.asset_sha256 != expected_hash)
    ):
        return "unavailable"  # revision/view stale — do not write ready

    status, blob, dim = extract_from_view_url(view.url, embedder=embedder)
    sha = view.asset_sha256 or expected_hash

    existing = (
        await db.execute(
            select(CharacterFaceEmbedding).where(
                CharacterFaceEmbedding.character_id == character_id,
                CharacterFaceEmbedding.sheet_revision == sheet_revision,
                CharacterFaceEmbedding.source_view_id == view_id,
                CharacterFaceEmbedding.source_asset_sha256 == sha,
                CharacterFaceEmbedding.model == model,
            )
        )
    ).scalar_one_or_none()

    if existing is None:
        existing = CharacterFaceEmbedding(
            character_id=character_id,
            sheet_revision=sheet_revision,
            source_view_id=view_id,
            source_asset_sha256=sha,
            model=model,
            dim=dim or 0,
            endian="little",
            embedding=blob,
            status=status,
            created_at=datetime.utcnow(),
        )
        db.add(existing)
    else:
        existing.dim = dim or 0
        existing.endian = "little"
        existing.embedding = blob
        existing.status = status
    await db.flush()
    return status


async def _claim_leases(db: AsyncSession, task: Task, worker_id: str) -> list[TaskLease]:
    rows = (
        await db.execute(
            select(TaskLease).where(
                TaskLease.task_id == task.id,
                TaskLease.status.in_(("pending", "leased", "processing")),
            )
        )
    ).scalars().all()
    if not rows:
        return []
    for row in rows:
        if (
            row.status in {"leased", "processing"}
            and row.worker_id
            and row.worker_id != worker_id
            and row.lease_until
            and row.lease_until > datetime.utcnow()
        ):
            return []
    now = datetime.utcnow()
    until = now + _LEASE_TTL
    for row in rows:
        row.worker_id = worker_id
        row.lease_token = uuid.uuid4().hex
        row.lease_until = until
        row.status = "processing"
        row.attempt = (row.attempt or 0) + 1
    await db.flush()
    return list(rows)


async def _finish_stale(
    db: AsyncSession, task: Task, leases: list[TaskLease], reason: str
) -> None:
    task.status = "completed"
    task.progress = 100
    task.completed_at = datetime.utcnow()
    task.result = {"stale": True, "reason": reason}
    for lease in leases:
        lease.status = "released"


__all__ = [
    "kick_face_embedding_worker",
    "process_next_pending_embedding_task",
    "run_face_embedding_task",
    "start_face_embedding_worker",
    "stop_face_embedding_worker",
]
