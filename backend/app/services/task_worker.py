"""Independent local production worker: claim, heartbeat, fenced finalize."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..models.character_consistency import TaskLease
from ..models.task import Task
from .character_guard import ActiveTaskExists, GuardError
from .public_scrub import scrub_public
from .task_events import append_task_event
from .task_runner import (
    ResultFenced,
    WorkflowLease,
    assert_workflow_lease,
    claim_workflow_task,
    heartbeat_workflow_lease,
    release_workflow_lease,
    transition_task,
)
from .task_states import TaskStatus, normalize_task_status

GLOBAL_WORKER_LEASE_KEY = "runtime:production-worker"
DEFAULT_LEASE_SECONDS = 60
DEFAULT_HEARTBEAT_SECONDS = 15


class TaskHandlerNotRegistered(GuardError):
    code = "TASK_HANDLER_NOT_REGISTERED"
    status_code = 500
    retryable = False


@dataclass(frozen=True)
class TaskExecutionContext:
    task_id: int
    task_type: str
    payload: dict
    checkpoint: dict
    lease: WorkflowLease


@dataclass(frozen=True)
class TaskExecutionResult:
    status: TaskStatus
    checkpoint: dict
    result: dict | None = None
    waiting_reason: str | None = None
    next_run_at: datetime | None = None


TaskHandler = Callable[[TaskExecutionContext], Awaitable[TaskExecutionResult]]


async def runtime_probe_handler(ctx: TaskExecutionContext) -> TaskExecutionResult:
    """Deterministic P1 probe handler — never calls a paid provider."""
    payload = ctx.payload or {}
    if payload.get("fail"):
        raise RuntimeError(str(payload.get("error") or "probe_failed"))
    if payload.get("wait_status"):
        return TaskExecutionResult(
            status=payload["wait_status"],  # type: ignore[arg-type]
            checkpoint={**(ctx.checkpoint or {}), "probe": "waiting"},
            waiting_reason=payload.get("waiting_reason"),
            next_run_at=payload.get("next_run_at"),
            result={"probe": True},
        )
    return TaskExecutionResult(
        status="succeeded",
        checkpoint={**(ctx.checkpoint or {}), "probe": "done"},
        result={"probe": True, "echo": payload.get("echo")},
    )


@dataclass
class TaskWorker:
    session_factory: async_sessionmaker[AsyncSession]
    worker_id: str = field(default_factory=lambda: f"worker-{uuid.uuid4().hex[:8]}")
    lease_seconds: int = DEFAULT_LEASE_SECONDS
    heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS
    _handlers: dict[str, TaskHandler] = field(default_factory=dict)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _global_epoch: int = 0
    _global_token: str = ""

    def register(self, task_type: str, handler: TaskHandler) -> None:
        self._handlers[task_type] = handler

    def stop(self) -> None:
        self._stop.set()

    async def acquire_global_lease(self, *, now: datetime | None = None) -> bool:
        now = now or datetime.utcnow()
        async with self.session_factory() as session:
            row = (
                await session.execute(
                    select(TaskLease).where(
                        TaskLease.operation_key == GLOBAL_WORKER_LEASE_KEY
                    )
                )
            ).scalar_one_or_none()
            if (
                row is not None
                and row.status in {"pending", "leased", "processing"}
                and row.lease_until
                and row.lease_until > now
                and row.worker_id != self.worker_id
            ):
                return False

            token = uuid.uuid4().hex
            if row is None:
                epoch = 1
                session.add(
                    TaskLease(
                        operation_key=GLOBAL_WORKER_LEASE_KEY,
                        task_id=None,
                        resource_type="runtime",
                        resource_id="production-worker",
                        operation="production-worker",
                        worker_id=self.worker_id,
                        lease_token=token,
                        lease_epoch=epoch,
                        lease_until=now + timedelta(seconds=self.lease_seconds),
                        status="leased",
                        created_at=now,
                    )
                )
            else:
                epoch = int(row.lease_epoch or 0) + (
                    0 if row.worker_id == self.worker_id else 1
                )
                if row.worker_id == self.worker_id:
                    epoch = int(row.lease_epoch or 1)
                row.worker_id = self.worker_id
                row.lease_token = token
                row.lease_epoch = epoch
                row.lease_until = now + timedelta(seconds=self.lease_seconds)
                row.status = "leased"
            await session.commit()
            self._global_epoch = epoch
            self._global_token = token
            return True

    async def _heartbeat_global(self, *, now: datetime) -> None:
        async with self.session_factory() as session:
            row = (
                await session.execute(
                    select(TaskLease).where(
                        TaskLease.operation_key == GLOBAL_WORKER_LEASE_KEY
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            if (
                row.worker_id != self.worker_id
                or row.lease_token != self._global_token
                or int(row.lease_epoch or 0) != int(self._global_epoch)
            ):
                return
            row.lease_until = now + timedelta(seconds=self.lease_seconds)
            await session.commit()

    async def _pick_eligible_task(
        self, session: AsyncSession, *, now: datetime
    ) -> Task | None:
        stmt = (
            select(Task)
            .where(
                Task.status.in_(("queued", "pending")),
                or_(Task.next_run_at.is_(None), Task.next_run_at <= now),
            )
            .order_by(Task.id.asc())
            .limit(1)
        )
        return (await session.execute(stmt)).scalars().first()

    async def run_once(self, *, now: datetime | None = None) -> Optional[int]:
        """Claim and execute one eligible task. Returns task_id or None."""
        now = now or datetime.utcnow()
        if not await self.acquire_global_lease(now=now):
            return None

        async with self.session_factory() as session:
            task = await self._pick_eligible_task(session, now=now)
            if task is None:
                await session.commit()
                return None

            handler = self._handlers.get(task.task_type)
            if handler is None:
                await append_task_event(
                    session,
                    task_id=task.id,
                    event_type="handler_missing",
                    level="error",
                    message=f"TASK_HANDLER_NOT_REGISTERED:{task.task_type}",
                )
                await transition_task(
                    session,
                    task,
                    "failed",
                    expected_state_version=task.state_version or 0,
                    error_message="TASK_HANDLER_NOT_REGISTERED",
                    completed_at=now,
                )
                await session.commit()
                return task.id

            # Normalize legacy pending → queued before claim.
            if task.status == "pending":
                task.status = "queued"
                await session.flush()

            try:
                lease = await claim_workflow_task(
                    session,
                    task_id=task.id,
                    worker_id=self.worker_id,
                    now=now,
                    lease_seconds=self.lease_seconds,
                )
            except ActiveTaskExists:
                await session.rollback()
                return None

            ctx = TaskExecutionContext(
                task_id=task.id,
                task_type=task.task_type,
                payload=dict(task.payload or {}),
                checkpoint=dict(task.checkpoint or {}),
                lease=lease,
            )
            await session.commit()

        # Handler runs outside any write transaction.
        try:
            result = await handler(ctx)
        except Exception as exc:  # noqa: BLE001 - record scrubbed failure
            async with self.session_factory() as session:
                try:
                    await assert_workflow_lease(session, ctx.lease)
                except ResultFenced:
                    await session.rollback()
                    return ctx.task_id
                task = await session.get(Task, ctx.task_id)
                assert task is not None
                await append_task_event(
                    session,
                    task_id=ctx.task_id,
                    event_type="handler_error",
                    level="error",
                    message=str(exc)[:500],
                    context=scrub_public({"error": str(exc), "api_key": "secret"}),
                )
                await release_workflow_lease(
                    session, ctx.lease, terminal_status="failed"
                )
                task = await session.get(Task, ctx.task_id)
                if task is not None:
                    task.error_message = str(exc)[:500]
                await session.commit()
            return ctx.task_id

        async with self.session_factory() as session:
            try:
                task = await assert_workflow_lease(session, ctx.lease)
            except ResultFenced:
                await session.rollback()
                return ctx.task_id

            task.checkpoint = result.checkpoint
            task.result = scrub_public(result.result) if result.result else None
            task.waiting_reason = result.waiting_reason
            task.next_run_at = result.next_run_at
            status = normalize_task_status(result.status)
            if status in {"succeeded", "failed", "cancelled"}:
                await release_workflow_lease(
                    session, ctx.lease, terminal_status=status  # type: ignore[arg-type]
                )
            else:
                await transition_task(
                    session,
                    task,
                    status,  # type: ignore[arg-type]
                    expected_state_version=task.state_version or 0,
                )
                # Keep lease released so recovery / later claim can proceed.
                row = (
                    await session.execute(
                        select(TaskLease).where(
                            TaskLease.operation_key == ctx.lease.operation_key
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.status = "released"
            await session.commit()
        return ctx.task_id

    async def run_forever(self, *, poll_seconds: float = 1.0) -> None:
        self._stop.clear()
        while not self._stop.is_set():
            now = datetime.utcnow()
            await self._heartbeat_global(now=now)
            await self.run_once(now=now)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=poll_seconds)
            except asyncio.TimeoutError:
                continue


def build_default_worker(
    session_factory: async_sessionmaker[AsyncSession], *, worker_id: str | None = None
) -> TaskWorker:
    worker = TaskWorker(
        session_factory=session_factory,
        worker_id=worker_id or f"worker-{uuid.uuid4().hex[:8]}",
    )
    worker.register("runtime_probe", runtime_probe_handler)
    return worker


__all__ = [
    "DEFAULT_HEARTBEAT_SECONDS",
    "DEFAULT_LEASE_SECONDS",
    "GLOBAL_WORKER_LEASE_KEY",
    "TaskExecutionContext",
    "TaskExecutionResult",
    "TaskHandler",
    "TaskHandlerNotRegistered",
    "TaskWorker",
    "build_default_worker",
    "runtime_probe_handler",
]
