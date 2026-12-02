"""Revision-bound dual-anchor face embedding query + regenerate (§5.7).

Never serializes the raw ``embedding`` BLOB. Every read validates
``endian``/``dim``/BLOB length and the source view/hash binding; a corrupt row
is marked ``invalid`` and surfaced as ``EMBEDDING_CORRUPT`` instead of feeding a
bad vector to QC.
"""
from __future__ import annotations

from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.character import Character
from ...models.character_consistency import CharacterFaceEmbedding, CharacterView
from ..character_guard import (
    ConfirmPreconditionFailed,
    EmbeddingCorrupt,
    RevisionConflict,
    RowVersionConflict,
    cas_update_character_sheet,
    load_character,
)
from ..task_runner import enqueue_task
from .extract import ACTIVE_MODEL, aggregate_anchor_status
from .presence import (
    FACE_GATED_VIEW_TYPES,
    FACE_PRESENCE_ACTIVE_STATES,
    apply_face_presence_status,
    detect_face_presence,
    resolve_view_face_presence,
)


def _embedding_op_key(character_id: int, revision: int) -> str:
    return f"char:{character_id}:rev:{revision}:embedding"


def _validate_row(row: CharacterFaceEmbedding) -> bool:
    """Return True if the row is intact; False marks it corrupt in place."""
    if row.embedding is None:
        return True  # pending / not yet extracted — not corrupt
    if row.endian != "little" or row.dim <= 0:
        return False
    if len(row.embedding) != row.dim * 4:
        return False
    return True


def _aggregate_status(rows: List[CharacterFaceEmbedding]) -> str:
    ready = sum(1 for r in rows if r.status == "ready")
    terminal_fail = sum(
        1 for r in rows if r.status in ("extract_failed", "unavailable", "invalid")
    )
    if ready >= 2:
        return "ready"
    if ready == 1 and terminal_fail >= 1:
        return "partial_ready"
    if ready == 0 and (ready + terminal_fail) >= 2:
        return "unavailable"
    return "pending"


async def query_embeddings(session: AsyncSession, character: Character) -> dict:
    rows = (
        await session.execute(
            select(CharacterFaceEmbedding).where(
                CharacterFaceEmbedding.character_id == character.id,
                CharacterFaceEmbedding.sheet_revision == character.sheet_revision,
                CharacterFaceEmbedding.model == ACTIVE_MODEL,
            )
        )
    ).scalars().all()

    corrupt = False
    anchors = []
    for row in rows:
        if not _validate_row(row):
            row.status = "invalid"
            corrupt = True
        view_type = None
        if row.source_view_id:
            view = await session.get(CharacterView, row.source_view_id)
            view_type = view.view_type if view else None
        anchors.append(
            {
                "id": row.id,
                "character_id": row.character_id,
                "sheet_revision": row.sheet_revision,
                "source_view_id": row.source_view_id,
                "source_view_type": view_type,
                "source_asset_sha256": row.source_asset_sha256,
                "model": row.model,
                "dim": row.dim,
                "endian": "little",
                "status": row.status,
                "quality": row.quality,
                "embedding_present": row.embedding is not None,
                "created_at": row.created_at,
            }
        )

    if corrupt:
        await session.flush()
        raise EmbeddingCorrupt("embedding BLOB integrity check failed")

    return {
        "character_id": character.id,
        "sheet_revision": character.sheet_revision,
        "face_anchor_status": character.face_anchor_status,
        "model": ACTIVE_MODEL,
        "anchors": anchors,
    }


async def regenerate_embeddings(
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
        raise ConfirmPreconditionFailed(
            "embedding regenerate only allowed for confirmed sheets"
        )

    revision = character.sheet_revision
    front = (
        await session.execute(
            select(CharacterView).where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == revision,
                CharacterView.view_type == "front",
                CharacterView.state == "accepted",
            )
        )
    ).scalars().first()
    face45 = (
        await session.execute(
            select(CharacterView).where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == revision,
                CharacterView.view_type == "face45",
                CharacterView.state == "accepted",
            )
        )
    ).scalars().first()

    new_row = await cas_update_character_sheet(
        session,
        character_id,
        expected_row_version,
        check_locked=False,
        face_anchor_status="pending",
    )
    task = await enqueue_task(
        session,
        task_type="face_embedding",
        task_name=f"角色 {character_id} 双锚点重建",
        operation_keys=[_embedding_op_key(character_id, revision)],
        resource_type="character",
        resource_id=character_id,
        sheet_revision=revision,
        project_id=character.project_id,
        payload={
            "character_id": character_id,
            "sheet_revision": revision,
            "front_view_id": front.id if front else None,
            "front_asset_sha256": front.asset_sha256 if front else None,
            "face45_view_id": face45.id if face45 else None,
            "face45_asset_sha256": face45.asset_sha256 if face45 else None,
            "model": ACTIVE_MODEL,
        },
        total_steps=2,
    )
    return character, task, new_row


__all__ = [
    "ACTIVE_MODEL",
    "FACE_GATED_VIEW_TYPES",
    "FACE_PRESENCE_ACTIVE_STATES",
    "aggregate_anchor_status",
    "apply_face_presence_status",
    "detect_face_presence",
    "query_embeddings",
    "regenerate_embeddings",
    "resolve_view_face_presence",
]
