"""Pure recovery decision matrix for the local production worker."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Optional

from .task_states import normalize_task_status

RecoveryAction = Literal[
    "run",
    "resume_checkpoint",
    "poll_provider",
    "needs_attention",
    "leave_waiting",
    "ignore",
]


@dataclass(frozen=True)
class AttemptSnapshot:
    state: str
    provider_request_id: Optional[str]
    next_poll_at: Optional[datetime]


@dataclass(frozen=True)
class TaskRecoverySnapshot:
    task_id: int
    status: str
    checkpoint: Optional[dict]
    waiting_reason: Optional[str]


@dataclass(frozen=True)
class RecoveryDecision:
    action: RecoveryAction
    target_status: Optional[str] = None
    reason: str = ""
    next_run_at: Optional[datetime] = None


def decide_recovery(
    task_snapshot: TaskRecoverySnapshot,
    attempts: list[AttemptSnapshot],
    *,
    lease_active: bool,
    now: datetime,
) -> RecoveryDecision:
    """Return a recovery decision without writing the DB or calling a provider."""
    status = normalize_task_status(task_snapshot.status)

    if lease_active:
        return RecoveryDecision(
            action="ignore",
            target_status=status,
            reason="lease_active",
        )

    if status in {"succeeded", "failed", "cancelled"}:
        return RecoveryDecision(action="ignore", target_status=status, reason="terminal")

    if status == "queued":
        return RecoveryDecision(action="run", target_status="queued", reason="eligible")

    if status == "waiting_user":
        return RecoveryDecision(
            action="leave_waiting",
            target_status="waiting_user",
            reason="waiting_user",
        )

    if status in {"waiting_provider", "needs_attention", "partial_failed"}:
        # Waiting / attention states are handled by explicit actions, not steal.
        if status == "waiting_provider":
            return RecoveryDecision(
                action="poll_provider",
                target_status="waiting_provider",
                reason="continue_provider_poll",
            )
        if status == "needs_attention":
            return RecoveryDecision(
                action="needs_attention",
                target_status="needs_attention",
                reason="manual_attention_required",
            )
        return RecoveryDecision(
            action="leave_waiting",
            target_status=status,
            reason="partial_failed_awaits_retry",
        )

    # running + no active lease
    latest = attempts[-1] if attempts else None
    if latest is None:
        return RecoveryDecision(
            action="resume_checkpoint",
            target_status="queued",
            reason="stale_local_step",
            next_run_at=now,
        )

    if latest.state in {"submitted", "reconciling"} and latest.provider_request_id:
        return RecoveryDecision(
            action="poll_provider",
            target_status="waiting_provider",
            reason="provider_request_id_present",
            next_run_at=latest.next_poll_at or now,
        )

    if latest.state == "unknown" or (
        latest.state in {"submitted", "reconciling"} and not latest.provider_request_id
    ):
        return RecoveryDecision(
            action="needs_attention",
            target_status="needs_attention",
            reason="provider_result_uncertain",
        )

    if latest.state in {"prepared", "failed"}:
        return RecoveryDecision(
            action="resume_checkpoint",
            target_status="queued",
            reason="retry_local_or_prepared",
            next_run_at=now,
        )

    return RecoveryDecision(
        action="resume_checkpoint",
        target_status="queued",
        reason="default_resume",
        next_run_at=now,
    )


__all__ = [
    "AttemptSnapshot",
    "RecoveryAction",
    "RecoveryDecision",
    "TaskRecoverySnapshot",
    "decide_recovery",
]
