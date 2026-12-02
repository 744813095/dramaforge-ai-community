"""Public schemas for the local persistent task runtime."""
from __future__ import annotations

from datetime import datetime
from typing import Any, List, Literal, Optional

from pydantic import BaseModel, Field

from app.services.task_states import TaskStatus as CanonicalTaskStatus

RecommendedAction = Literal[
    "inspect",
    "cancel",
    "resume",
    "reconcile",
    "confirm_retry",
    "retry_failed",
    "export",
]


class TaskEventOut(BaseModel):
    id: int
    task_id: int
    run_id: Optional[str] = None
    event_type: str
    level: str
    message: str
    stage: Optional[str] = None
    shot_number: Optional[int] = None
    context: Optional[dict[str, Any]] = None
    created_at: datetime


class TaskActionOut(BaseModel):
    task_id: int
    status: CanonicalTaskStatus
    recommended_actions: List[RecommendedAction] = Field(default_factory=list)
    message: Optional[str] = None
    attempt_id: Optional[str] = None


class RuntimeErrorOut(BaseModel):
    error_code: str
    message: str
    stage: Optional[str] = None
    shot_number: Optional[int] = None
    task_id: Optional[int] = None
    retryable: bool = False
    recommended_action: Optional[RecommendedAction] = None
    detail: dict[str, Any] = Field(default_factory=dict)


class TaskRuntimeOut(BaseModel):
    id: int
    task_type: str
    task_name: str
    status: CanonicalTaskStatus
    progress: int = Field(..., ge=0, le=100)
    total_steps: int = 0
    current_stage: Optional[str] = None
    waiting_reason: Optional[str] = None
    recommended_actions: List[RecommendedAction] = Field(default_factory=list)
    checkpoint: Optional[dict[str, Any]] = None
    result: Optional[dict[str, Any]] = None
    error_message: Optional[str] = None
    next_run_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


__all__ = [
    "RecommendedAction",
    "RuntimeErrorOut",
    "TaskActionOut",
    "TaskEventOut",
    "TaskRuntimeOut",
]
