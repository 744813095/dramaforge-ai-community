"""Character sheet view state machine + lock/unlock transactions (§5).

The API layer stays thin: routes validate Pydantic, check ownership, call one
of these domain functions, and set status/headers. All guard checks, view state
transitions, parent CAS and task/operation creation happen inside a single short
transaction here.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import List, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character import Character
from ..models.character_consistency import AssetProvenance, CharacterView, TaskLease
from .character_guard import (
    ActiveTaskExists,
    ConfirmPreconditionFailed,
    FaceNotDetected,
    RevisionConflict,
    RowVersionConflict,
    StaleDependency,
    ViewNotFound,
    ViewStateConflict,
    cas_update_character_sheet,
    guard_sheet_writable,
    load_character,
)
from .task_runner import enqueue_task

VIEW_TYPES = ("front", "side", "back", "face45")
DERIVED_VIEW_TYPES = ("side", "back", "face45")
_HISTORY_STATES = ("historical", "rejected", "stale_dependency", "failed")
_FACE_GATED_VIEWS = ("front", "face45")
_FACE_ACCEPT_BLOCKED = ("pending", "no_face")
_ACTIVE_LEASE_STATES = ("pending", "leased", "processing")


def _op_key(character_id: int, revision: int, view_type: str, op: str = "generate") -> str:
    return f"char:{character_id}:rev:{revision}:{view_type}:{op}"


def _embedding_op_key(character_id: int, revision: int) -> str:
    return f"char:{character_id}:rev:{revision}:embedding"


# --------------------------------------------------------------------------- #
# View projection (§5.2)
# --------------------------------------------------------------------------- #
async def _views_at_revision(
    session: AsyncSession, character_id: int, revision: int
) -> List[CharacterView]:
    rows = (
        await session.execute(
            select(CharacterView).where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == revision,
            )
        )
    ).scalars().all()
    return list(rows)


def _slot(view_type: str, views: List[CharacterView], include_history: bool) -> dict:
    current = next(
        (v for v in views if v.view_type == view_type and v.state == "accepted"), None
    )
    candidate = next(
        (v for v in views if v.view_type == view_type and v.state == "candidate"), None
    )
    history = [
        v for v in views if v.view_type == view_type and v.state in _HISTORY_STATES
    ]
    history.sort(key=lambda v: (v.attempt, v.created_at or datetime.min), reverse=True)
    return {
        "view_type": view_type,
        "current": current,
        "candidate": candidate,
        "history": history if include_history else [],
        "history_count": len(history),
    }


async def build_views_payload(
    session: AsyncSession, character: Character, include_history: bool = True
) -> dict:
    views = await _views_at_revision(session, character.id, character.sheet_revision)
    return {
        "character_id": character.id,
        "sheet_revision": character.sheet_revision,
        "sheet_row_version": character.sheet_row_version,
        "sheet_phase": character.sheet_phase,
        "views": {vt: _slot(vt, views, include_history) for vt in VIEW_TYPES},
    }


def _thumb(view: Optional[CharacterView]) -> Optional[dict]:
    if view is None:
        return None
    return {
        "id": view.id,
        "view_type": view.view_type,
        "state": view.state,
        "thumbnail_url": view.thumbnail_url,
        "face_presence_status": view.face_presence_status,
        "row_version": view.row_version,
    }


async def build_summary(session: AsyncSession, character: Character) -> dict:
    views = await _views_at_revision(session, character.id, character.sheet_revision)
    summary = {}
    for vt in VIEW_TYPES:
        slot = _slot(vt, views, include_history=False)
        summary[vt] = {
            "view_type": vt,
            "current": _thumb(slot["current"]),
            "candidate": _thumb(slot["candidate"]),
            "history_count": slot["history_count"],
        }
    return summary


# --------------------------------------------------------------------------- #
# generate (§5.1)
# --------------------------------------------------------------------------- #
async def generate_views(
    session: AsyncSession,
    character_id: int,
    *,
    expected_sheet_revision: int,
    expected_row_version: int,
    retry_failed: bool = False,
):
    character = await guard_sheet_writable(
        session,
        character_id,
        expected_sheet_revision=expected_sheet_revision,
        expected_row_version=expected_row_version,
    )
    phase = character.sheet_phase

    if phase == "pending_confirm":
        raise ConfirmPreconditionFailed(
            "sheet package is pending confirm; reject a single view instead"
        )
    if phase == "generating":
        task_id = await _active_task_id(session, character_id, character.sheet_revision)
        raise ActiveTaskExists("sheet generation already in progress", task_id=task_id)

    if phase == "none":
        new_revision = 1
        target_view_types = list(VIEW_TYPES)
        new_row = await cas_update_character_sheet(
            session,
            character_id,
            expected_row_version,
            sheet_revision=new_revision,
            sheet_phase="queued",
        )
    elif phase == "failed" and retry_failed:
        new_revision = character.sheet_revision
        views = await _views_at_revision(session, character_id, new_revision)
        # Keep accepted + still-usable candidates from a partial run; only regenerate gaps.
        keep = {
            v.view_type
            for v in views
            if v.state in ("accepted", "candidate") and (v.url or v.artifact_id)
        }
        target_view_types = [vt for vt in VIEW_TYPES if vt not in keep]
        if not target_view_types:
            # All four views already exist — reopen confirm with a completed marker task.
            new_row = await cas_update_character_sheet(
                session,
                character_id,
                expected_row_version,
                sheet_phase="pending_confirm",
            )
            task = await enqueue_task(
                session,
                task_type="sheet_views",
                task_name=f"角色 {character_id} 定妆视图已齐",
                operation_keys=[],
                resource_type="character",
                resource_id=character_id,
                sheet_revision=new_revision,
                project_id=character.project_id,
                payload={
                    "character_id": character_id,
                    "sheet_revision": new_revision,
                    "sheet_row_version": new_row,
                    "view_types": [],
                    "required_views": len(VIEW_TYPES),
                    "reopened": True,
                },
                total_steps=0,
            )
            task.status = "completed"
            task.progress = 100
            task.completed_at = datetime.utcnow()
            await session.flush()
            return character, task, new_revision, new_row
        new_row = await cas_update_character_sheet(
            session, character_id, expected_row_version, sheet_phase="queued"
        )
    elif phase == "queued":
        active = await _active_task_id(session, character_id, character.sheet_revision)
        if active is not None:
            raise ActiveTaskExists("sheet generation already queued", task_id=active)
        new_revision = character.sheet_revision or 1
        target_view_types = list(VIEW_TYPES)
        new_row = character.sheet_row_version
    else:  # failed without retry_failed
        raise ConfirmPreconditionFailed(
            f"cannot generate views from phase={phase} without retry_failed"
        )

    op_keys = [_op_key(character_id, new_revision, vt) for vt in target_view_types]
    payload = {
        "character_id": character_id,
        "sheet_revision": new_revision,
        "sheet_row_version": new_row,
        "view_types": target_view_types,
        "required_views": len(VIEW_TYPES),
    }
    task = await enqueue_task(
        session,
        task_type="sheet_views",
        task_name=f"角色 {character_id} 定妆视图生成",
        operation_keys=op_keys,
        resource_type="character",
        resource_id=character_id,
        sheet_revision=new_revision,
        project_id=character.project_id,
        payload=payload,
        total_steps=len(target_view_types),
    )
    return character, task, new_revision, new_row


async def _active_task_id(
    session: AsyncSession, character_id: int, revision: int
) -> Optional[int]:
    lease = (
        await session.execute(
            select(TaskLease).where(
                TaskLease.resource_type == "character",
                TaskLease.resource_id == str(character_id),
                TaskLease.sheet_revision == revision,
                TaskLease.status.in_(_ACTIVE_LEASE_STATES),
            )
        )
    ).scalars().first()
    return lease.task_id if lease else None


# --------------------------------------------------------------------------- #
# accept (§5.3)
# --------------------------------------------------------------------------- #
async def accept_view(
    session: AsyncSession,
    character_id: int,
    view_id: str,
    *,
    expected_sheet_revision: int,
    expected_row_version: int,
    expected_view_row_version: int,
):
    character = await guard_sheet_writable(
        session,
        character_id,
        expected_sheet_revision=expected_sheet_revision,
        expected_row_version=expected_row_version,
    )
    view = await session.get(CharacterView, view_id)
    if view is None or view.character_id != character_id:
        raise ViewNotFound(f"view {view_id} not found")
    if view.sheet_revision != character.sheet_revision:
        raise StaleDependency("view belongs to a stale revision")
    if view.state != "candidate":
        raise ViewStateConflict(f"view {view_id} is {view.state}, not candidate")
    if view.row_version != expected_view_row_version:
        raise RowVersionConflict(
            "view row version conflict",
            details={
                "character_id": character_id,
                "view_id": view_id,
                "expected_view_row_version": expected_view_row_version,
                "current_view_row_version": view.row_version,
            },
        )
    if (
        view.view_type in _FACE_GATED_VIEWS
        and view.face_presence_status in _FACE_ACCEPT_BLOCKED
    ):
        raise FaceNotDetected(
            f"{view.view_type} face presence is {view.face_presence_status}"
        )

    now = datetime.utcnow()
    # Demote prior accepted of the same view_type.
    prior = next(
        (
            v
            for v in await _views_at_revision(session, character_id, character.sheet_revision)
            if v.view_type == view.view_type and v.state == "accepted"
        ),
        None,
    )
    if prior is not None:
        prior.state = "historical"
        prior.row_version += 1
        prior.decided_at = now

    view.state = "accepted"
    view.row_version += 1
    view.decided_at = now

    invalidated: List[str] = []
    if view.view_type == "front":
        derived = [
            v
            for v in await _views_at_revision(session, character_id, character.sheet_revision)
            if v.view_type in DERIVED_VIEW_TYPES and v.state in ("accepted", "candidate")
        ]
        for d in derived:
            if d.based_on_view_id != view.id:
                d.state = "stale_dependency"
                d.row_version += 1
                d.decided_at = now
                invalidated.append(d.id)

    # Recompute phase.
    all_views = await _views_at_revision(session, character_id, character.sheet_revision)
    accepted_types = {v.view_type for v in all_views if v.state == "accepted"}
    new_phase = "pending_confirm" if len(accepted_types) == len(VIEW_TYPES) else "generating"

    fields = {"sheet_phase": new_phase}
    if view.view_type == "front" and view.url:
        fields["image_url"] = view.url
    new_row = await cas_update_character_sheet(
        session, character_id, expected_row_version, **fields
    )
    await session.flush()
    return character, view, new_row, invalidated


# --------------------------------------------------------------------------- #
# reject (§5.4)
# --------------------------------------------------------------------------- #
async def reject_view(
    session: AsyncSession,
    character_id: int,
    view_id: str,
    *,
    expected_sheet_revision: int,
    expected_row_version: int,
    expected_view_row_version: int,
    reason: str,
):
    character = await guard_sheet_writable(
        session,
        character_id,
        expected_sheet_revision=expected_sheet_revision,
        expected_row_version=expected_row_version,
    )
    view = await session.get(CharacterView, view_id)
    if view is None or view.character_id != character_id:
        raise ViewNotFound(f"view {view_id} not found")
    if view.sheet_revision != character.sheet_revision:
        raise StaleDependency("view belongs to a stale revision")
    if view.state != "candidate":
        raise ViewStateConflict(f"view {view_id} is {view.state}, not candidate")
    if view.row_version != expected_view_row_version:
        raise RowVersionConflict(
            "view row version conflict",
            details={
                "character_id": character_id,
                "view_id": view_id,
                "expected_view_row_version": expected_view_row_version,
                "current_view_row_version": view.row_version,
            },
        )

    now = datetime.utcnow()
    view.state = "rejected"
    view.row_version += 1
    view.decided_at = now

    new_row = await cas_update_character_sheet(
        session, character_id, expected_row_version, sheet_phase="generating"
    )
    # reject + enqueue are atomic: a unique operation collision rolls back all.
    op_keys = [_op_key(character_id, character.sheet_revision, view.view_type, "redraw")]
    task = await enqueue_task(
        session,
        task_type="sheet_view_redraw",
        task_name=f"角色 {character_id} {view.view_type} 视图重抽",
        operation_keys=op_keys,
        resource_type="character",
        resource_id=character_id,
        sheet_revision=character.sheet_revision,
        project_id=character.project_id,
        payload={
            "character_id": character_id,
            "sheet_revision": character.sheet_revision,
            "sheet_row_version": new_row,
            "view_type": view.view_type,
            "reason": reason,
            "prev_attempt": view.attempt,
        },
        total_steps=1,
    )
    return character, task, new_row


# --------------------------------------------------------------------------- #
# lock / confirm (§5.5)
# --------------------------------------------------------------------------- #
async def lock_sheet(
    session: AsyncSession,
    character_id: int,
    *,
    expected_sheet_revision: int,
    expected_row_version: int,
):
    character = await guard_sheet_writable(
        session,
        character_id,
        expected_sheet_revision=expected_sheet_revision,
        expected_row_version=expected_row_version,
    )
    if character.sheet_phase != "pending_confirm":
        raise ConfirmPreconditionFailed(
            f"sheet phase is {character.sheet_phase}, expected pending_confirm"
        )

    views = await _views_at_revision(session, character_id, character.sheet_revision)
    accepted = {}
    for vt in VIEW_TYPES:
        matches = [v for v in views if v.view_type == vt and v.state == "accepted"]
        if len(matches) != 1:
            raise ConfirmPreconditionFailed(
                f"view {vt} must have exactly one accepted view (found {len(matches)})"
            )
        accepted[vt] = matches[0]

    front = accepted["front"]
    for vt in DERIVED_VIEW_TYPES:
        if accepted[vt].based_on_view_id != front.id:
            raise ConfirmPreconditionFailed(
                f"{vt} is not based on the current accepted front"
            )
    for vt in _FACE_GATED_VIEWS:
        if accepted[vt].face_presence_status in ("pending", "no_face", "unchecked"):
            raise FaceNotDetected(
                f"{vt} face presence is {accepted[vt].face_presence_status}"
            )

    active = await _active_task_id(session, character_id, character.sheet_revision)
    if active is not None:
        raise ActiveTaskExists("active operation on current revision", task_id=active)

    new_row = await cas_update_character_sheet(
        session,
        character_id,
        expected_row_version,
        sheet_phase="confirmed",
        sheet_locked_at=datetime.utcnow(),
        face_anchor_status="pending",
    )
    task = await enqueue_task(
        session,
        task_type="face_embedding",
        task_name=f"角色 {character_id} 双锚点 embedding",
        operation_keys=[_embedding_op_key(character_id, character.sheet_revision)],
        resource_type="character",
        resource_id=character_id,
        sheet_revision=character.sheet_revision,
        project_id=character.project_id,
        payload={
            "character_id": character_id,
            "sheet_revision": character.sheet_revision,
            "front_view_id": front.id,
            "front_asset_sha256": front.asset_sha256,
            "face45_view_id": accepted["face45"].id,
            "face45_asset_sha256": accepted["face45"].asset_sha256,
        },
        total_steps=2,
    )
    return character, task, new_row


# --------------------------------------------------------------------------- #
# unlock (§5.6)
# --------------------------------------------------------------------------- #
async def unlock_sheet(
    session: AsyncSession,
    character_id: int,
    *,
    expected_sheet_revision: int,
    expected_row_version: int,
):
    character = await load_character(session, character_id)
    if character.sheet_revision != expected_sheet_revision:
        raise RevisionConflict(
            "sheet revision conflict",
            details={
                "character_id": character_id,
                "expected_sheet_revision": expected_sheet_revision,
                "current_sheet_revision": character.sheet_revision,
                "expected_row_version": expected_row_version,
                "current_row_version": character.sheet_row_version,
            },
        )
    if character.sheet_row_version != expected_row_version:
        raise RowVersionConflict(
            "sheet row version conflict",
            details={
                "character_id": character_id,
                "expected_sheet_revision": expected_sheet_revision,
                "current_sheet_revision": character.sheet_revision,
                "expected_row_version": expected_row_version,
                "current_row_version": character.sheet_row_version,
            },
        )

    if character.sheet_phase != "confirmed":
        # Idempotent no-op: double CAS matched but nothing to unlock.
        return character, 0, 0, 0

    old_revision = character.sheet_revision
    new_row = await cas_update_character_sheet(
        session,
        character_id,
        expected_row_version,
        check_locked=False,
        sheet_revision=old_revision + 1,
        sheet_phase="queued",
        sheet_locked_at=None,
        face_anchor_status="none",
    )

    # Archive current accepted/candidate views of the old revision.
    now = datetime.utcnow()
    cleared = 0
    for v in await _views_at_revision(session, character_id, old_revision):
        if v.state in ("accepted", "candidate"):
            v.state = "historical"
            v.row_version += 1
            v.decided_at = now
            cleared += 1

    # Mark related current provenance stale.
    stale_result = await session.execute(
        update(AssetProvenance)
        .where(
            AssetProvenance.character_id == character_id,
            AssetProvenance.is_current == True,  # noqa: E712
            AssetProvenance.is_stale == False,  # noqa: E712
        )
        .values(is_stale=True, stale_reason=f"unlock_revision_{old_revision}")
    )
    stale_count = stale_result.rowcount or 0
    await session.flush()
    return character, stale_count, 0, cleared


__all__ = [
    "VIEW_TYPES",
    "build_views_payload",
    "build_summary",
    "generate_views",
    "accept_view",
    "reject_view",
    "lock_sheet",
    "unlock_sheet",
]
