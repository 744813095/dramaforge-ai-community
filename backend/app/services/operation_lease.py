"""Dual operation-lease acquisition for the first-frame TOCTOU gate (P0-C Batch 5).

The first-frame pipeline must atomically occupy two kinds of logical operation
before ever reaching a provider (§2.4, §3.4):

* one **storyboard operation** (``storyboard:{id}:gen:{token}:{op}``) — only one
  owner task per storyboard generation may submit;
* the **sorted character-ref operations**
  (``charref:{character_id}:r{rev}:storyboard:{id}:gen:{token}:{op}``) — a shot
  consumes each character's confirmed snapshot exactly once.

Everything is written into the existing ``task_leases`` table (P0-A). The single
CAS gate is ``storyboards.media_generation_token``: a caller must present the
token it snapshotted, otherwise a concurrent unlock/force is detected as
``STORYBOARD_TOKEN_CHANGED``.

Atomicity is real, not simulated: ``task_leases.operation_key`` is the primary
key, so two sessions racing for the same character-ref key resolve to one
winner (INSERT) and one loser (``REFERENCE_LEASE_HELD``) at the DB layer.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character_consistency import TaskLease
from ..models.storyboard import Storyboard
from .character_guard import GuardError
from .media_artifact import StoryboardNotFound

_ACTIVE_STATES = ("pending", "leased", "processing")
FIRST_FRAME_LEASE_SECONDS = 15 * 60


# --------------------------------------------------------------------------- #
# Errors (§7.2)
# --------------------------------------------------------------------------- #
class StoryboardTokenChanged(GuardError):
    code = "STORYBOARD_TOKEN_CHANGED"
    status_code = 409
    retryable = True


class OperationInFlight(GuardError):
    code = "OPERATION_IN_FLIGHT"
    status_code = 409
    retryable = True


class ReferenceLeaseHeld(GuardError):
    code = "REFERENCE_LEASE_HELD"
    status_code = 409
    retryable = True


class LeaseRevoked(GuardError):
    code = "LEASE_REVOKED"
    status_code = 409
    retryable = False


class LeaseLost(GuardError):
    code = "LEASE_LOST"
    status_code = 409
    retryable = False


# --------------------------------------------------------------------------- #
# Key factories — video / comic / autopilot MUST all use these so the same
# storyboard generation shares one operation key (dual-lock dedup).
# --------------------------------------------------------------------------- #
def first_frame_operation_key(storyboard_id: int, generation_token: int, op: str = "first_frame") -> str:
    return f"storyboard:{storyboard_id}:gen:{generation_token}:{op}"


def character_ref_operation_key(
    character_id: int,
    sheet_revision: int,
    storyboard_id: int,
    generation_token: int,
    op: str = "first_frame",
) -> str:
    return (
        f"charref:{character_id}:r{sheet_revision}:"
        f"storyboard:{storyboard_id}:gen:{generation_token}:{op}"
    )


@dataclass
class Lease:
    operation_key: str
    worker_id: str
    lease_epoch: int
    lease_token: str
    op_id: str


def _deadline(now: datetime, lease_seconds: int) -> datetime:
    return now + timedelta(seconds=lease_seconds)


def _is_fresh(row: TaskLease, now: datetime, lease_seconds: int) -> bool:
    if row.status not in _ACTIVE_STATES:
        return False
    if row.lease_until is not None:
        return row.lease_until > now
    return row.created_at > now - timedelta(seconds=lease_seconds)


def _assign_lease(
    row: TaskLease,
    holder_id: str,
    now: datetime,
    lease_seconds: int,
) -> Lease:
    row.lease_epoch = int(row.lease_epoch or 0) + 1
    row.worker_id = holder_id
    row.lease_token = uuid.uuid4().hex
    row.lease_until = _deadline(now, lease_seconds)
    row.status = "leased"
    return Lease(
        row.operation_key,
        holder_id,
        row.lease_epoch,
        row.lease_token,
        row.operation,
    )


# --------------------------------------------------------------------------- #
# Storyboard operation lease (CAS on media_generation_token)
# --------------------------------------------------------------------------- #
async def acquire_storyboard_lease(
    session: AsyncSession,
    storyboard_id: int,
    op_id: str,
    expected_token: int,
    holder_id: str,
    *,
    now: Optional[datetime] = None,
    lease_seconds: int = FIRST_FRAME_LEASE_SECONDS,
) -> Lease:
    """Occupy the single storyboard operation, verifying the generation token.

    Raises :class:`StoryboardTokenChanged` when a concurrent unlock/force moved
    ``media_generation_token``, and :class:`OperationInFlight` when another
    holder already owns the same operation (dedup: the loser polls, never
    submits).
    """
    now = now or datetime.utcnow()
    sb = await session.get(Storyboard, storyboard_id)
    if sb is None:
        raise StoryboardNotFound(
            f"storyboard {storyboard_id} not found", details={"storyboard_id": storyboard_id}
        )
    if sb.media_generation_token != expected_token:
        raise StoryboardTokenChanged(
            "storyboard media generation token changed",
            details={
                "storyboard_id": storyboard_id,
                "expected_token": expected_token,
                "current_token": sb.media_generation_token,
            },
        )

    op_key = first_frame_operation_key(storyboard_id, expected_token, op_id)
    existing = (
        await session.execute(select(TaskLease).where(TaskLease.operation_key == op_key))
    ).scalar_one_or_none()
    if existing is not None:
        fresh = _is_fresh(existing, now, lease_seconds)
        if fresh and existing.worker_id != holder_id:
            raise OperationInFlight(
                "storyboard first-frame operation already in flight",
                task_id=existing.task_id,
                details={"operation_key": op_key, "holder": existing.worker_id},
            )
        if fresh and existing.worker_id == holder_id:
            existing.lease_until = _deadline(now, lease_seconds)
            if not existing.lease_token:
                existing.lease_token = uuid.uuid4().hex
            return Lease(op_key, holder_id, existing.lease_epoch, existing.lease_token or "", op_id)
        # Expired or terminal rows are reused in place. Incrementing the epoch
        # fences any late result still carrying the previous Lease value.
        lease = _assign_lease(existing, holder_id, now, lease_seconds)
        await session.flush()
        return lease

    token = uuid.uuid4().hex
    session.add(
        TaskLease(
            operation_key=op_key,
            resource_type="storyboard",
            resource_id=str(storyboard_id),
            sheet_revision=None,
            operation=op_id,
            worker_id=holder_id,
            lease_token=token,
            lease_epoch=0,
            lease_until=_deadline(now, lease_seconds),
            status="leased",
        )
    )
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise OperationInFlight(
            "storyboard first-frame operation already in flight",
            details={"operation_key": op_key},
        ) from exc
    return Lease(op_key, holder_id, 0, token, op_id)


# --------------------------------------------------------------------------- #
# Character-ref operation leases (sorted, atomic batch)
# --------------------------------------------------------------------------- #
async def acquire_character_ref_leases(
    session: AsyncSession,
    ref_keys: Iterable[str],
    op_id: str,
    holder_id: str,
    *,
    now: Optional[datetime] = None,
    lease_seconds: int = FIRST_FRAME_LEASE_SECONDS,
) -> List[Lease]:
    """Occupy every character-ref operation for a shot atomically.

    Keys are always processed **sorted** to impose a global order and avoid
    deadlocks (§2.4). If any key is already held by another active holder the
    whole batch rolls back and raises :class:`ReferenceLeaseHeld`.
    """
    now = now or datetime.utcnow()
    keys = sorted(set(ref_keys))
    # Pre-check: any active foreign holder fails the whole batch before writes.
    if keys:
        rows = (
            await session.execute(select(TaskLease).where(TaskLease.operation_key.in_(keys)))
        ).scalars().all()
        by_key = {r.operation_key: r for r in rows}
        for key in keys:
            row = by_key.get(key)
            if (
                row is not None
                and _is_fresh(row, now, lease_seconds)
                and row.worker_id != holder_id
            ):
                raise ReferenceLeaseHeld(
                    "character reference operation already leased",
                    details={"operation_key": key, "holder": row.worker_id},
                )

    leases: List[Lease] = []
    inserted: List[str] = []
    for key in keys:
        current = (
            await session.execute(select(TaskLease).where(TaskLease.operation_key == key))
        ).scalar_one_or_none()
        if current is not None:
            if _is_fresh(current, now, lease_seconds) and current.worker_id == holder_id:
                # Idempotent re-entry for a lease we already actively hold.
                current.lease_until = _deadline(now, lease_seconds)
                if not current.lease_token:
                    current.lease_token = uuid.uuid4().hex
                leases.append(
                    Lease(key, holder_id, current.lease_epoch, current.lease_token or "", op_id)
                )
                continue
            # Expired or terminal row: reuse in place (never DELETE — FK-safe).
            leases.append(_assign_lease(current, holder_id, now, lease_seconds))
            continue
        token = uuid.uuid4().hex
        session.add(
            TaskLease(
                operation_key=key,
                resource_type="charref",
                resource_id=key,
                operation=op_id,
                worker_id=holder_id,
                lease_token=token,
                lease_epoch=0,
                lease_until=_deadline(now, lease_seconds),
                status="leased",
            )
        )
        inserted.append(key)
        leases.append(Lease(key, holder_id, 0, token, op_id))
    try:
        await session.flush()
    except IntegrityError as exc:
        if inserted:
            await session.rollback()
        raise ReferenceLeaseHeld(
            "character reference operation already leased",
            details={"operation_keys": inserted},
        ) from exc
    return leases


# --------------------------------------------------------------------------- #
# Release / takeover / fencing
# --------------------------------------------------------------------------- #
async def release_leases(session: AsyncSession, holder_id: str) -> int:
    """Soft-release every active lease held by ``holder_id``. Returns the count.

    Rows are transitioned to ``status='released'`` rather than deleted, because
    ``generation_attempts.operation_key`` FK-references ``task_leases`` — a later
    acquire reuses the released row in place. A released lease is terminal, so it
    no longer blocks a new holder or a fresh generation.
    """
    rows = (
        await session.execute(
            select(TaskLease).where(
                TaskLease.worker_id == holder_id,
                TaskLease.status.in_(_ACTIVE_STATES),
            )
        )
    ).scalars().all()
    for row in rows:
        row.status = "released"
        row.lease_until = datetime.utcnow()
    await session.flush()
    return len(rows)


async def force_takeover(
    session: AsyncSession,
    holder_id: str,
    new_holder: str,
    reason: str,
    *,
    now: Optional[datetime] = None,
    lease_seconds: int = FIRST_FRAME_LEASE_SECONDS,
) -> List[Lease]:
    """Force a new holder onto the current leases (writes history, keeps rows).

    The original lease row is *not* deleted; its ``lease_epoch`` is bumped and
    ``worker_id`` reassigned, so the previous holder's :func:`assert_lease`
    fails with :class:`LeaseRevoked` (fencing). The reason is stamped onto the
    lease so the takeover is auditable.
    """
    now = now or datetime.utcnow()
    rows = (
        await session.execute(select(TaskLease).where(TaskLease.worker_id == holder_id))
    ).scalars().all()
    taken: List[Lease] = []
    for row in rows:
        row.lease_epoch += 1
        row.worker_id = new_holder
        token = uuid.uuid4().hex
        row.lease_token = token
        row.lease_until = _deadline(now, lease_seconds)
        row.status = "leased"
        row.provider_request_id = (row.provider_request_id or "") + f"|takeover:{reason}"
        taken.append(Lease(row.operation_key, new_holder, row.lease_epoch, token, row.operation))
    await session.flush()
    return taken


async def assert_lease(session: AsyncSession, lease: Lease) -> None:
    """Fence check: the on-disk lease must still match ``lease`` epoch/holder.

    Raises :class:`LeaseLost` when the row vanished and :class:`LeaseRevoked`
    when a takeover bumped the epoch or reassigned the holder.
    """
    row = (
        await session.execute(
            select(TaskLease)
            .where(TaskLease.operation_key == lease.operation_key)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LeaseLost(
            "lease no longer exists", details={"operation_key": lease.operation_key}
        )
    if (
        row.worker_id != lease.worker_id
        or row.lease_epoch != lease.lease_epoch
        or row.lease_token != lease.lease_token
    ):
        raise LeaseRevoked(
            "lease was taken over",
            details={
                "operation_key": lease.operation_key,
                "expected_epoch": lease.lease_epoch,
                "current_epoch": row.lease_epoch,
            },
        )


__all__ = [
    "Lease",
    "StoryboardTokenChanged",
    "OperationInFlight",
    "ReferenceLeaseHeld",
    "LeaseRevoked",
    "LeaseLost",
    "FIRST_FRAME_LEASE_SECONDS",
    "first_frame_operation_key",
    "character_ref_operation_key",
    "acquire_storyboard_lease",
    "acquire_character_ref_leases",
    "release_leases",
    "force_takeover",
    "assert_lease",
]
