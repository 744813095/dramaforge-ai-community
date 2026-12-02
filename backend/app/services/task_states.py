"""Canonical task status constants, normalization, and transition checks.

Pure module: no FastAPI or SQLAlchemy imports.
"""
from __future__ import annotations

from typing import Literal

TaskStatus = Literal[
    "queued",
    "running",
    "waiting_user",
    "waiting_provider",
    "needs_attention",
    "partial_failed",
    "succeeded",
    "failed",
    "cancelled",
]

CANONICAL_STATUSES = frozenset(
    {
        "queued",
        "running",
        "waiting_user",
        "waiting_provider",
        "needs_attention",
        "partial_failed",
        "succeeded",
        "failed",
        "cancelled",
    }
)

LEGACY_STATUS_MAP = {
    "pending": "queued",
    "leased": "running",
    "processing": "running",
    "completed": "succeeded",
    "done": "succeeded",
}

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset(
        {
            "waiting_user",
            "waiting_provider",
            "needs_attention",
            "partial_failed",
            "succeeded",
            "failed",
            "cancelled",
        }
    ),
    "waiting_user": frozenset({"queued", "cancelled"}),
    "waiting_provider": frozenset(
        {
            "queued",
            "succeeded",
            "failed",
            "needs_attention",
            "cancelled",
        }
    ),
    "needs_attention": frozenset(
        {
            "waiting_provider",
            "queued",
            "failed",
            "cancelled",
        }
    ),
    "partial_failed": frozenset({"queued", "cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

ACTIVE_STATUSES = frozenset({"queued", "running"})
WAITING_STATUSES = frozenset(
    {
        "waiting_user",
        "waiting_provider",
        "needs_attention",
        "partial_failed",
    }
)
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


class InvalidTaskTransition(ValueError):
    code = "INVALID_TASK_TRANSITION"

    def __init__(
        self,
        message: str,
        *,
        current: str | None = None,
        target: str | None = None,
    ) -> None:
        super().__init__(message)
        self.current = current
        self.target = target


def normalize_task_status(value: str) -> TaskStatus:
    if value in CANONICAL_STATUSES:
        return value  # type: ignore[return-value]
    mapped = LEGACY_STATUS_MAP.get(value)
    if mapped is not None:
        return mapped  # type: ignore[return-value]
    raise InvalidTaskTransition(
        f"unknown task status: {value!r}",
        current=value,
        target=None,
    )


def assert_task_transition(current: str, target: TaskStatus) -> None:
    current_norm = normalize_task_status(current)
    target_norm = normalize_task_status(target)
    allowed = ALLOWED_TRANSITIONS[current_norm]
    if target_norm not in allowed:
        raise InvalidTaskTransition(
            f"illegal task transition: {current_norm!r} -> {target_norm!r}",
            current=current_norm,
            target=target_norm,
        )


def is_active(value: str) -> bool:
    return normalize_task_status(value) in ACTIVE_STATUSES


def is_waiting(value: str) -> bool:
    return normalize_task_status(value) in WAITING_STATUSES


def is_terminal(value: str) -> bool:
    return normalize_task_status(value) in TERMINAL_STATUSES


__all__ = [
    "ACTIVE_STATUSES",
    "ALLOWED_TRANSITIONS",
    "CANONICAL_STATUSES",
    "InvalidTaskTransition",
    "LEGACY_STATUS_MAP",
    "TERMINAL_STATUSES",
    "TaskStatus",
    "WAITING_STATUSES",
    "assert_task_transition",
    "is_active",
    "is_terminal",
    "is_waiting",
    "normalize_task_status",
]
