"""State-checked resume/cancel/reconcile/confirm-retry commands."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character_consistency import GenerationAttempt, TaskLease
from ..models.task import Task
from .character_guard import GuardError, TaskNotFound
from .generation_attempt import list_attempts, start_attempt
from .task_events import append_task_event
from .task_runner import (
    get_public_task,
    recommended_actions_for,
    transition_task,
    workflow_operation_key,
)
from .task_states import InvalidTaskTransition, normalize_task_status


class InvalidTaskAction(GuardError):
    code = "INVALID_TASK_ACTION"
    status_code = 409
    retryable = False


def _now() -> datetime:
    return datetime.utcnow()


async def _get_task(session: AsyncSession, task_id: int) -> Task:
    task = await session.get(Task, task_id)
    if task is None:
        raise TaskNotFound(f"task {task_id} not found")
    return task


async def _latest_attempt_for_task(
    session: AsyncSession, task_id: int
) -> Optional[GenerationAttempt]:
    op_key = workflow_operation_key(task_id)
    attempts = await list_attempts(session, op_key, limit=100)
    if attempts:
        return attempts[-1]
    # Fall back to any lease owned by this task.
    leases = (
        await session.execute(select(TaskLease).where(TaskLease.task_id == task_id))
    ).scalars().all()
    latest: Optional[GenerationAttempt] = None
    for lease in leases:
        rows = await list_attempts(session, lease.operation_key, limit=100)
        if rows and (latest is None or rows[-1].attempt >= latest.attempt):
            latest = rows[-1]
    return latest


async def resume_task(session: AsyncSession, task_id: int) -> dict[str, Any]:
    task = await _get_task(session, task_id)
    status = normalize_task_status(task.status)
    if status not in {"waiting_user", "partial_failed"}:
        raise InvalidTaskAction(
            f"resume not allowed from {status}",
            task_id=task_id,
            details={"status": status, "recommended_action": "inspect"},
        )
    try:
        await transition_task(
            session,
            task,
            "queued",
            expected_state_version=task.state_version or 0,
            next_run_at=_now(),
            waiting_reason=None,
        )
    except InvalidTaskTransition as exc:
        raise InvalidTaskAction(
            str(exc),
            task_id=task_id,
            details={"current": exc.current, "target": exc.target},
        ) from exc
    await append_task_event(
        session,
        task_id=task_id,
        event_type="resume",
        message="task resumed to queued",
    )
    return await get_public_task(session, task_id)


async def cancel_task(session: AsyncSession, task_id: int) -> dict[str, Any]:
    task = await _get_task(session, task_id)
    status = normalize_task_status(task.status)
    if status == "cancelled":
        return await get_public_task(session, task_id)
    if status in {"succeeded", "failed"}:
        raise InvalidTaskAction(
            f"cancel not allowed from {status}",
            task_id=task_id,
            details={"status": status},
        )
    task.cancel_requested_at = _now()
    try:
        await transition_task(
            session,
            task,
            "cancelled",
            expected_state_version=task.state_version or 0,
            completed_at=_now(),
        )
    except InvalidTaskTransition as exc:
        raise InvalidTaskAction(str(exc), task_id=task_id) from exc
    await append_task_event(
        session,
        task_id=task_id,
        event_type="cancel",
        message="task cancelled",
    )
    return await get_public_task(session, task_id)


async def reconcile_task(session: AsyncSession, task_id: int) -> dict[str, Any]:
    """Query-only reconciliation: never creates a GenerationAttempt."""
    task = await _get_task(session, task_id)
    status = normalize_task_status(task.status)
    attempt = await _latest_attempt_for_task(session, task_id)

    if status not in {"needs_attention", "waiting_provider"}:
        raise InvalidTaskAction(
            f"reconcile not allowed from {status}",
            task_id=task_id,
            details={"status": status},
        )

    if attempt and attempt.provider_request_id:
        if status == "needs_attention":
            await transition_task(
                session,
                task,
                "waiting_provider",
                expected_state_version=task.state_version or 0,
                waiting_reason="provider_poll",
            )
        attempt.last_polled_at = _now()
        attempt.reconcile_reason = "manual_reconcile"
        await append_task_event(
            session,
            task_id=task_id,
            event_type="reconcile",
            message="continue polling provider request",
            context={"provider_request_id": attempt.provider_request_id},
        )
    else:
        # Remain needs_attention; recommend confirm_retry.
        if status != "needs_attention":
            await transition_task(
                session,
                task,
                "needs_attention",
                expected_state_version=task.state_version or 0,
                waiting_reason="provider_uncertain",
            )
        await append_task_event(
            session,
            task_id=task_id,
            event_type="reconcile",
            message="no provider request id; confirm_retry required",
        )

    public = await get_public_task(session, task_id)
    if not (attempt and attempt.provider_request_id):
        public["recommended_actions"] = ["confirm_retry"]
    return public


async def confirm_retry(session: AsyncSession, task_id: int) -> dict[str, Any]:
    """User-authorized new attempt after uncertainty. Only from needs_attention."""
    task = await _get_task(session, task_id)
    status = normalize_task_status(task.status)
    if status != "needs_attention":
        raise InvalidTaskAction(
            f"confirm_retry requires needs_attention, got {status}",
            task_id=task_id,
            details={"status": status},
        )

    op_key = workflow_operation_key(task_id)
    # Ensure a lease row exists so FK on generation_attempts is satisfied.
    lease = await session.get(TaskLease, op_key)
    if lease is None:
        session.add(
            TaskLease(
                operation_key=op_key,
                task_id=task_id,
                resource_type="task",
                resource_id=str(task_id),
                operation="workflow",
                status="pending",
                lease_epoch=0,
                created_at=_now(),
            )
        )
        await session.flush()

    existing = await list_attempts(session, op_key, limit=100)
    active = [
        a
        for a in existing
        if a.state in {"prepared", "submitted", "reconciling"}
    ]
    if active:
        attempt = active[-1]
    else:
        attempt = await start_attempt(session, op_key, refs_hash="confirm-retry")

    await transition_task(
        session,
        task,
        "queued",
        expected_state_version=task.state_version or 0,
        next_run_at=_now(),
        waiting_reason=None,
    )
    await append_task_event(
        session,
        task_id=task_id,
        event_type="confirm_retry",
        message="user authorized new generation attempt",
        context={"attempt_id": attempt.id, "attempt": attempt.attempt},
    )
    public = await get_public_task(session, task_id)
    public["attempt_id"] = attempt.id
    return public


async def count_attempts(session: AsyncSession, operation_key: str) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(GenerationAttempt)
        .where(GenerationAttempt.operation_key == operation_key)
    )
    return int(result.scalar() or 0)


__all__ = [
    "InvalidTaskAction",
    "cancel_task",
    "confirm_retry",
    "count_attempts",
    "reconcile_task",
    "resume_task",
]
