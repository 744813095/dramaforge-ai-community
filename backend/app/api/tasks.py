"""Canonical unified task query + recovery actions (§4.2 / P1 runtime).

``GET /api/tasks/{id}`` is the only persistent task polling surface. Action
endpoints mutate state only through :mod:`app.services.task_actions`.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..services.task_actions import (
    cancel_task,
    confirm_retry,
    reconcile_task,
    resume_task,
)
from ..services.task_events import list_task_events
from ..services.task_runner import get_public_task

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("/{task_id}")
async def get_task(task_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    return await get_public_task(db, task_id)


@router.get("/{task_id}/events")
async def get_task_events(
    task_id: int,
    after_id: Optional[int] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    events = await list_task_events(db, task_id, after_id=after_id, limit=limit)
    return [
        {
            "id": e.id,
            "task_id": e.task_id,
            "run_id": e.run_id,
            "event_type": e.event_type,
            "level": e.level,
            "message": e.message,
            "stage": e.stage,
            "shot_number": e.shot_number,
            "context": e.context_json,
            "created_at": e.created_at,
        }
        for e in events
    ]


@router.post("/{task_id}/resume", status_code=202)
async def post_resume(
    task_id: int, response: Response, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    data = await resume_task(db, task_id)
    response.status_code = 202
    return data


@router.post("/{task_id}/cancel", status_code=202)
async def post_cancel(
    task_id: int, response: Response, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    data = await cancel_task(db, task_id)
    response.status_code = 202
    return data


@router.post("/{task_id}/reconcile", status_code=202)
async def post_reconcile(
    task_id: int, response: Response, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    data = await reconcile_task(db, task_id)
    response.status_code = 202
    return data


@router.post("/{task_id}/confirm-retry", status_code=202)
async def post_confirm_retry(
    task_id: int, response: Response, db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    data = await confirm_retry(db, task_id)
    response.status_code = 202
    return data
