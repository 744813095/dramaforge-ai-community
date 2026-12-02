"""Append-only, scrubbed task event service."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.task import Task
from ..models.task_event import TaskEvent
from .character_guard import TaskNotFound
from .public_scrub import scrub_public

MAX_EVENT_MESSAGE_LENGTH = 2000
DEFAULT_EVENT_LIMIT = 100
MAX_EVENT_LIMIT = 500


async def append_task_event(
    session: AsyncSession,
    *,
    task_id: int,
    event_type: str,
    message: str,
    level: str = "info",
    run_id: str | None = None,
    stage: str | None = None,
    shot_number: int | None = None,
    context: dict | None = None,
) -> TaskEvent:
    task = await session.get(Task, task_id)
    if task is None:
        raise TaskNotFound(f"task {task_id} not found")

    cleaned_context: Optional[dict[str, Any]] = None
    if context is not None:
        scrubbed = scrub_public(context)
        cleaned_context = scrubbed if isinstance(scrubbed, dict) else {"value": scrubbed}

    event = TaskEvent(
        task_id=task_id,
        run_id=run_id,
        event_type=event_type,
        level=level or "info",
        message=(message or "")[:MAX_EVENT_MESSAGE_LENGTH],
        stage=stage,
        shot_number=shot_number,
        context_json=cleaned_context,
        created_at=datetime.utcnow(),
    )
    session.add(event)
    await session.flush()
    return event


async def list_task_events(
    session: AsyncSession,
    task_id: int,
    *,
    after_id: int | None = None,
    limit: int = DEFAULT_EVENT_LIMIT,
) -> list[TaskEvent]:
    task = await session.get(Task, task_id)
    if task is None:
        raise TaskNotFound(f"task {task_id} not found")

    safe_limit = max(1, min(int(limit or DEFAULT_EVENT_LIMIT), MAX_EVENT_LIMIT))
    stmt = select(TaskEvent).where(TaskEvent.task_id == task_id)
    if after_id is not None:
        stmt = stmt.where(TaskEvent.id > after_id)
    stmt = stmt.order_by(TaskEvent.id.asc()).limit(safe_limit)
    return list((await session.execute(stmt)).scalars().all())


__all__ = [
    "DEFAULT_EVENT_LIMIT",
    "MAX_EVENT_LIMIT",
    "MAX_EVENT_MESSAGE_LENGTH",
    "append_task_event",
    "list_task_events",
]
