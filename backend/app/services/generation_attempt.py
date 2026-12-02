"""Per-operation generation-attempt ledger (P0-C Batch 5, §6.4).

Every first-frame provider round-trip is bracketed by one row in
``generation_attempts``. The row is the idempotency / billing anchor: it is
written *before* the provider is called (``start_attempt`` → state
``prepared``), advanced when the provider returns (``mark_provider_success`` →
``reconciling`` with the provider request id + exact wire byte count), and
closed once the artifact is finalized (``mark_finalized`` → ``succeeded``) or on
error (``mark_failed`` → ``failed``/``unknown``).

The table has no ``artifact_id`` column; an attempt is tied to its artifact via
the shared ``operation_key`` (also stored on the artifact as ``source_op``), so
no schema change is needed to correlate the two.

State values are constrained by the 0003 CHECK
(``prepared/submitted/reconciling/succeeded/failed/unknown``); this module never
writes anything outside that set.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character_consistency import GenerationAttempt
from .character_guard import GuardError


class AttemptNotFound(GuardError):
    code = "ATTEMPT_NOT_FOUND"
    status_code = 404
    retryable = False


def _idempotency_key(operation_key: str, attempt: int, refs_hash: str) -> str:
    return f"{operation_key}:a{attempt}:{(refs_hash or '')[:16]}"


async def start_attempt(
    session: AsyncSession,
    operation_key: str,
    refs_hash: str,
    *,
    idempotency_key: Optional[str] = None,
    request_sha256: Optional[str] = None,
) -> GenerationAttempt:
    """Open a ``prepared`` attempt before any provider call.

    The attempt number is monotonic per ``operation_key`` so a retry after a
    failure lands on a distinct ``(operation_key, attempt)`` row rather than
    clobbering the previous one.
    """
    prev = (
        await session.execute(
            select(func.max(GenerationAttempt.attempt)).where(
                GenerationAttempt.operation_key == operation_key
            )
        )
    ).scalar()
    attempt = 0 if prev is None else int(prev) + 1
    row = GenerationAttempt(
        id=uuid.uuid4().hex,
        operation_key=operation_key,
        attempt=attempt,
        idempotency_key=idempotency_key or _idempotency_key(operation_key, attempt, refs_hash),
        state="prepared",
        request_sha256=request_sha256,
    )
    session.add(row)
    await session.flush()
    return row


async def _get(session: AsyncSession, attempt_id: str) -> GenerationAttempt:
    row = await session.get(GenerationAttempt, attempt_id)
    if row is None:
        raise AttemptNotFound(
            f"generation attempt {attempt_id} not found",
            details={"attempt_id": attempt_id},
        )
    return row


async def mark_submitted(
    session: AsyncSession,
    attempt_id: str,
    *,
    request_sha256: Optional[str] = None,
    wire_bytes: Optional[int] = None,
) -> GenerationAttempt:
    """Stamp the attempt as sent to the provider (billing may now occur)."""
    row = await _get(session, attempt_id)
    row.state = "submitted"
    row.submitted_at = datetime.utcnow()
    if request_sha256 is not None:
        row.request_sha256 = request_sha256
    if wire_bytes is not None:
        row.wire_bytes = wire_bytes
    await session.flush()
    return row


async def mark_provider_success(
    session: AsyncSession,
    attempt_id: str,
    *,
    provider_request_id: Optional[str] = None,
    wire_bytes: Optional[int] = None,
    request_sha256: Optional[str] = None,
) -> GenerationAttempt:
    """Provider returned a result; the attempt now awaits finalize CAS."""
    row = await _get(session, attempt_id)
    row.state = "reconciling"
    if row.submitted_at is None:
        row.submitted_at = datetime.utcnow()
    if provider_request_id is not None:
        row.provider_request_id = provider_request_id
    if wire_bytes is not None:
        row.wire_bytes = wire_bytes
    if request_sha256 is not None:
        row.request_sha256 = request_sha256
    await session.flush()
    return row


async def mark_finalized(session: AsyncSession, attempt_id: str) -> GenerationAttempt:
    """The artifact was finalized as current; the attempt succeeded."""
    row = await _get(session, attempt_id)
    row.state = "succeeded"
    row.completed_at = datetime.utcnow()
    await session.flush()
    return row


async def mark_failed(
    session: AsyncSession,
    attempt_id: str,
    *,
    error_code: Optional[str] = None,
    recoverable: bool = True,
) -> GenerationAttempt:
    """Close the attempt on error.

    A recoverable error (provider timeout / unknown outcome) records
    ``unknown`` so reconciliation can revisit it; a definitive error records
    ``failed``.
    """
    row = await _get(session, attempt_id)
    row.state = "unknown" if recoverable else "failed"
    row.error_code = error_code
    row.completed_at = datetime.utcnow()
    await session.flush()
    return row


async def list_attempts(
    session: AsyncSession, operation_key: str, *, limit: int = 50
) -> list[GenerationAttempt]:
    stmt = (
        select(GenerationAttempt)
        .where(GenerationAttempt.operation_key == operation_key)
        .order_by(GenerationAttempt.attempt)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


__all__ = [
    "AttemptNotFound",
    "start_attempt",
    "mark_submitted",
    "mark_provider_success",
    "mark_finalized",
    "mark_failed",
    "list_attempts",
]
