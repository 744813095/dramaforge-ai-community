"""Persistent task enqueue + public query + atomic operation occupancy (§4.2, ADR-1/6).

The single source of truth for asynchronous character-consistency work is the
``tasks`` table plus ``task_leases`` for logical operation occupancy/fencing.
This module owns:

* ``enqueue_task`` — create a ``tasks`` row and its logical operations atomically
  in the caller's transaction; a duplicate operation key surfaces as
  ``ACTIVE_TASK_EXISTS`` carrying the existing ``task_id``.
* ``get_public_task`` — read a task + lease summaries, scrubbed by an allow-list
  so no lease token / provider secret / data URI / embedding ever leaks.
* workflow claim/heartbeat/fencing — ``workflow:{task_id}`` leases for the
  local production worker.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, List, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character_consistency import TaskLease
from ..models.task import Task
from .character_guard import ActiveTaskExists, GuardError, TaskNotFound
from .public_scrub import scrub_public
from .task_states import (
    TaskStatus,
    assert_task_transition,
    normalize_task_status,
)

# Public, active (non-terminal) task/lease states.
_ACTIVE_TASK_STATES = ("pending", "leased", "processing", "queued", "running")
_ACTIVE_LEASE_STATES = ("pending", "leased", "processing")
_WORKFLOW_LEASE_ACTIVE = ("pending", "leased", "processing")


class ResultFenced(GuardError):
    code = "RESULT_FENCED"
    status_code = 409
    retryable = False


class TaskStateConflict(GuardError):
    code = "TASK_STATE_CONFLICT"
    status_code = 409
    retryable = True


@dataclass(frozen=True)
class WorkflowLease:
    task_id: int
    operation_key: str
    worker_id: str
    lease_token: str
    lease_epoch: int
    lease_until: datetime


def workflow_operation_key(task_id: int) -> str:
    return f"workflow:{task_id}"


def recommended_actions_for(status: str) -> list[str]:
    """Return design-section-7 recommended actions for a (possibly legacy) status."""
    canonical = normalize_task_status(status)
    mapping = {
        "queued": ["cancel"],
        "running": ["inspect", "cancel"],
        "waiting_user": ["resume"],
        "waiting_provider": ["reconcile", "cancel"],
        "needs_attention": ["reconcile", "confirm_retry"],
        "partial_failed": ["retry_failed", "cancel"],
        "succeeded": ["inspect", "export"],
        "failed": ["resume"],
        "cancelled": [],
    }
    return list(mapping.get(canonical, ["inspect"]))


async def enqueue_task(
    session: AsyncSession,
    *,
    task_type: str,
    task_name: str,
    operation_keys: Iterable[str],
    resource_type: str,
    resource_id: str,
    sheet_revision: Optional[int] = None,
    project_id: Optional[int] = None,
    episode_id: Optional[int] = None,
    payload: Optional[dict] = None,
    total_steps: int = 0,
    capability_profile_version: Optional[str] = None,
) -> Task:
    """Create a task + its logical operation leases in the current transaction.

    Raises :class:`ActiveTaskExists` (carrying the existing ``task_id`` when it
    can be located) if any operation key is already occupied by an active lease.
    """
    op_keys = list(operation_keys)

    # Pre-check active occupancy so we can return the existing task id; clear
    # terminal leases sharing the same key so the operation can be re-enqueued.
    if op_keys:
        existing_rows = (
            await session.execute(
                select(TaskLease).where(TaskLease.operation_key.in_(op_keys))
            )
        ).scalars().all()
        for lease in existing_rows:
            if lease.status in _ACTIVE_LEASE_STATES:
                raise ActiveTaskExists(
                    f"operation {lease.operation_key} already active",
                    task_id=lease.task_id,
                    details={"operation_key": lease.operation_key},
                )
        if existing_rows:
            await session.execute(
                delete(TaskLease).where(
                    TaskLease.operation_key.in_([r.operation_key for r in existing_rows])
                )
            )
            await session.flush()

    task = Task(
        task_type=task_type,
        task_name=task_name,
        project_id=project_id,
        episode_id=episode_id,
        status="pending",
        progress=0,
        total_steps=total_steps,
        payload=payload,
        capability_profile_version=capability_profile_version,
        created_at=datetime.utcnow(),
    )
    session.add(task)
    await session.flush()  # assign task.id

    for op_key in op_keys:
        session.add(
            TaskLease(
                operation_key=op_key,
                task_id=task.id,
                resource_type=resource_type,
                resource_id=str(resource_id),
                sheet_revision=sheet_revision,
                operation=op_key.rsplit(":", 1)[-1],
                status="pending",
            )
        )
    try:
        await session.flush()
    except IntegrityError as exc:  # duplicate operation key raced us
        await session.rollback()
        raise ActiveTaskExists(
            "operation already active", details={"operation_keys": op_keys}
        ) from exc
    return task


def _lease_summary(lease: TaskLease) -> dict:
    return {
        "operation_key": lease.operation_key,
        "status": lease.status,
        "worker_id": lease.worker_id,
        "lease_epoch": lease.lease_epoch,
        "lease_until": lease.lease_until,
    }


async def get_public_task(session: AsyncSession, task_id: int) -> dict:
    """Return an allow-list-scrubbed public view of a task + lease summaries."""
    task = await session.get(Task, task_id)
    if task is None:
        raise TaskNotFound(f"task {task_id} not found")

    leases = (
        await session.execute(
            select(TaskLease).where(TaskLease.task_id == task_id)
        )
    ).scalars().all()

    return {
        "id": task.id,
        "task_type": task.task_type,
        "task_name": task.task_name,
        "status": _public_status(task.status),
        "progress": max(0, min(100, task.progress or 0)),
        "total_steps": task.total_steps or 0,
        "current_stage": getattr(task, "current_stage", None),
        "waiting_reason": getattr(task, "waiting_reason", None),
        "recommended_actions": recommended_actions_for(task.status),
        "checkpoint": scrub_public(task.checkpoint) if task.checkpoint else None,
        "result": scrub_public(task.result) if task.result else None,
        "error_message": task.error_message,
        "leases": [_lease_summary(l) for l in leases],
        "next_run_at": getattr(task, "next_run_at", None),
        "updated_at": getattr(task, "updated_at", None),
        "started_at": task.started_at,
        "completed_at": task.completed_at,
        "created_at": task.created_at,
    }


_LEGACY_STATUS_MAP = {
    "running": "processing",
    "done": "completed",
    "queued": "pending",
    "succeeded": "completed",
}


def _public_status(status: Optional[str]) -> str:
    """Map canonical runtime statuses to legacy TaskOut-compatible values.

    Unknown/legacy rows pass through unchanged so existing clients keep working.
    """
    raw = status or "pending"
    return _LEGACY_STATUS_MAP.get(raw, raw)


async def find_active_task_id(
    session: AsyncSession, operation_keys: Iterable[str]
) -> Optional[int]:
    existing = (
        await session.execute(
            select(TaskLease).where(
                TaskLease.operation_key.in_(list(operation_keys)),
                TaskLease.status.in_(_ACTIVE_LEASE_STATES),
            )
        )
    ).scalars().first()
    return existing.task_id if existing else None


def _lease_is_active(row: TaskLease, *, now: datetime) -> bool:
    if row.status not in _WORKFLOW_LEASE_ACTIVE:
        return False
    if row.lease_until is None:
        return True
    return row.lease_until > now


async def claim_workflow_task(
    session: AsyncSession,
    *,
    task_id: int,
    worker_id: str,
    now: datetime,
    lease_seconds: int,
) -> WorkflowLease:
    """Atomically occupy ``workflow:{task_id}`` and CAS the task to ``running``."""
    task = await session.get(Task, task_id)
    if task is None:
        raise TaskNotFound(f"task {task_id} not found")

    op_key = workflow_operation_key(task_id)
    existing = (
        await session.execute(
            select(TaskLease).where(TaskLease.operation_key == op_key)
        )
    ).scalar_one_or_none()

    if existing is not None and _lease_is_active(existing, now=now):
        raise ActiveTaskExists(
            f"workflow {task_id} already claimed",
            task_id=existing.task_id or task_id,
            details={"operation_key": op_key, "worker_id": existing.worker_id},
        )

    canonical = normalize_task_status(task.status)
    takeover = existing is not None and not _lease_is_active(existing, now=now)
    if canonical == "queued":
        await transition_task(
            session,
            task,
            "running",
            expected_state_version=task.state_version or 0,
            started_at=now,
        )
    elif canonical == "running" and takeover:
        # Expired owner: reclaim without a status transition.
        task.updated_at = now
    else:
        raise ActiveTaskExists(
            f"task {task_id} is not claimable from status {canonical}",
            task_id=task_id,
            details={"status": canonical},
        )

    token = uuid.uuid4().hex
    lease_until = now + timedelta(seconds=int(lease_seconds))
    if existing is None:
        epoch = 1
        session.add(
            TaskLease(
                operation_key=op_key,
                task_id=task_id,
                resource_type="task",
                resource_id=str(task_id),
                operation="workflow",
                worker_id=worker_id,
                lease_token=token,
                lease_epoch=epoch,
                lease_until=lease_until,
                status="leased",
                created_at=now,
            )
        )
    else:
        epoch = int(existing.lease_epoch or 0) + 1
        existing.task_id = task_id
        existing.worker_id = worker_id
        existing.lease_token = token
        existing.lease_epoch = epoch
        existing.lease_until = lease_until
        existing.status = "leased"
        existing.operation = "workflow"
        existing.resource_type = "task"
        existing.resource_id = str(task_id)

    await session.flush()
    return WorkflowLease(
        task_id=task_id,
        operation_key=op_key,
        worker_id=worker_id,
        lease_token=token,
        lease_epoch=epoch,
        lease_until=lease_until,
    )


async def heartbeat_workflow_lease(
    session: AsyncSession,
    lease: WorkflowLease,
    *,
    now: datetime,
    lease_seconds: int,
) -> WorkflowLease:
    row = await assert_workflow_lease_row(session, lease)
    lease_until = now + timedelta(seconds=int(lease_seconds))
    row.lease_until = lease_until
    row.status = "leased"
    await session.flush()
    return WorkflowLease(
        task_id=lease.task_id,
        operation_key=lease.operation_key,
        worker_id=lease.worker_id,
        lease_token=lease.lease_token,
        lease_epoch=lease.lease_epoch,
        lease_until=lease_until,
    )


async def assert_workflow_lease_row(
    session: AsyncSession, lease: WorkflowLease
) -> TaskLease:
    row = (
        await session.execute(
            select(TaskLease).where(TaskLease.operation_key == lease.operation_key)
        )
    ).scalar_one_or_none()
    if row is None:
        raise ResultFenced(
            "workflow lease missing",
            task_id=lease.task_id,
            details={"operation_key": lease.operation_key},
        )
    if (
        row.worker_id != lease.worker_id
        or row.lease_token != lease.lease_token
        or int(row.lease_epoch or 0) != int(lease.lease_epoch)
        or row.status not in _WORKFLOW_LEASE_ACTIVE
    ):
        raise ResultFenced(
            "workflow lease fenced",
            task_id=lease.task_id,
            details={
                "operation_key": lease.operation_key,
                "expected_epoch": lease.lease_epoch,
                "current_epoch": row.lease_epoch,
            },
        )
    return row


async def assert_workflow_lease(
    session: AsyncSession,
    lease: WorkflowLease,
    *,
    task_state_version: int | None = None,
) -> Task:
    await assert_workflow_lease_row(session, lease)
    task = await session.get(Task, lease.task_id)
    if task is None:
        raise TaskNotFound(f"task {lease.task_id} not found")
    if task_state_version is not None and int(task.state_version or 0) != int(
        task_state_version
    ):
        raise TaskStateConflict(
            "task state version mismatch",
            task_id=lease.task_id,
            details={
                "expected_state_version": task_state_version,
                "current_state_version": task.state_version,
            },
        )
    return task


async def release_workflow_lease(
    session: AsyncSession,
    lease: WorkflowLease,
    *,
    terminal_status: TaskStatus | None = None,
) -> None:
    row = await assert_workflow_lease_row(session, lease)
    row.status = "completed" if terminal_status else "released"
    row.lease_until = datetime.utcnow()
    if terminal_status is not None:
        task = await session.get(Task, lease.task_id)
        if task is None:
            raise TaskNotFound(f"task {lease.task_id} not found")
        await transition_task(
            session,
            task,
            terminal_status,
            expected_state_version=task.state_version or 0,
            completed_at=datetime.utcnow(),
        )
    await session.flush()


async def transition_task(
    session: AsyncSession,
    task: Task,
    target: TaskStatus,
    *,
    expected_state_version: int,
    **changes: Any,
) -> Task:
    assert_task_transition(task.status, target)
    now = changes.pop("updated_at", datetime.utcnow())
    values = {
        "status": target,
        "state_version": int(expected_state_version) + 1,
        "updated_at": now,
        **changes,
    }
    result = await session.execute(
        update(Task)
        .where(
            Task.id == task.id,
            Task.state_version == int(expected_state_version),
        )
        .values(**values)
    )
    if result.rowcount == 0:
        raise TaskStateConflict(
            "task state version conflict",
            task_id=task.id,
            details={
                "expected_state_version": expected_state_version,
                "target": target,
            },
        )
    for key, value in values.items():
        setattr(task, key, value)
    await session.flush()
    return task


__all__ = [
    "ResultFenced",
    "TaskStateConflict",
    "WorkflowLease",
    "assert_workflow_lease",
    "claim_workflow_task",
    "enqueue_task",
    "find_active_task_id",
    "get_public_task",
    "heartbeat_workflow_lease",
    "recommended_actions_for",
    "release_workflow_lease",
    "scrub_public",
    "transition_task",
    "workflow_operation_key",
    "_public_status",
]
