"""P0-C artifact history / provenance query router (Batch 2, §5.2).

Read-only, *redacted* surface over :mod:`app.services.media_artifact`. No
endpoint here ever returns a ``url`` mirror, data URI, wire bytes, provider
secret, or full prompt — only structured provenance summaries.

Route shapes are disambiguated by segment count:

* ``GET  /api/artifacts/{character_id}/current``   (two segments)
* ``GET  /api/artifacts/{character_id}/history``   (two segments)
* ``GET  /api/artifacts/{artifact_id}``            (one segment)
* ``POST /api/artifacts/{artifact_id}/stale``      (two segments)
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.character_consistency import AssetProvenance
from ..services import media_artifact
from ..services.media_artifact import InvalidArtifactKind
from .schemas import ARTIFACT_KINDS, MediaArtifactSummaryOut

router = APIRouter(prefix="/api/artifacts", tags=["media-artifacts"])


class StaleRequest(BaseModel):
    reason: str


def _summary(row: AssetProvenance) -> MediaArtifactSummaryOut:
    meta = row.metadata_json or {}
    return MediaArtifactSummaryOut(
        id=row.artifact_id,
        kind=row.kind,
        source_op=meta.get("source_op"),
        refs_count=int(meta.get("refs_count", 0) or 0),
        refs_hash=meta.get("refs_hash"),
        status=media_artifact.artifact_status(row),
        created_at=row.generated_at,
        finalized_at=meta.get("finalized_at"),
    )


def _validate_kind(kind: str) -> None:
    if kind not in ARTIFACT_KINDS:
        raise InvalidArtifactKind(
            f"invalid artifact kind {kind!r}",
            details={"kind": kind, "allowed": list(ARTIFACT_KINDS)},
        )


@router.get("/{character_id}/current", response_model=Optional[MediaArtifactSummaryOut])
async def get_current(
    character_id: int,
    kind: str = Query("character_portrait"),
    db: AsyncSession = Depends(get_db),
) -> Optional[MediaArtifactSummaryOut]:
    _validate_kind(kind)
    row = await media_artifact.get_current_artifact(db, kind, character_id=character_id)
    return _summary(row) if row is not None else None


@router.get("/{character_id}/history", response_model=list[MediaArtifactSummaryOut])
async def get_history(
    character_id: int,
    kind: str = Query("character_portrait"),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[MediaArtifactSummaryOut]:
    _validate_kind(kind)
    rows = await media_artifact.list_history(
        db, kind, limit=limit, character_id=character_id
    )
    return [_summary(r) for r in rows]


@router.get("/{artifact_id}", response_model=MediaArtifactSummaryOut)
async def get_artifact(
    artifact_id: str, db: AsyncSession = Depends(get_db)
) -> MediaArtifactSummaryOut:
    row = await media_artifact.get_artifact(db, artifact_id)
    return _summary(row)


@router.post("/{artifact_id}/stale", response_model=MediaArtifactSummaryOut)
async def mark_stale(
    artifact_id: str,
    body: StaleRequest,
    db: AsyncSession = Depends(get_db),
) -> MediaArtifactSummaryOut:
    await media_artifact.mark_stale(db, body.reason, artifact_id=artifact_id)
    row = await media_artifact.get_artifact(db, artifact_id)
    return _summary(row)


__all__ = ["router"]
