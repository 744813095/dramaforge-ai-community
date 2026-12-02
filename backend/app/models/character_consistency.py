"""Character-consistency v3 ORM models (P0-A).

These map the four new first-class entities created by Alembic revision
``0002_character_consistency_v3``. Only structure is defined here; the state
machines and workers that drive them are P0-B/C.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


class CharacterView(Base):
    """A single sheet view attempt (candidate / accepted / historical / ...)."""

    __tablename__ = "character_views"
    __table_args__ = (
        UniqueConstraint(
            "character_id", "sheet_revision", "view_type", "attempt",
            name="uq_view_character_revision_type_attempt",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    character_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("characters.id", ondelete="CASCADE"), nullable=False
    )
    sheet_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    view_type: Mapped[str] = mapped_column(String(20), nullable=False)  # front/side/back/face45
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="candidate")
    based_on_view_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("character_views.id")
    )
    artifact_id: Mapped[Optional[str]] = mapped_column(String(36))
    url: Mapped[Optional[str]] = mapped_column(String(1000))
    thumbnail_url: Mapped[Optional[str]] = mapped_column(String(1000))
    asset_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    face_presence_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="unchecked"
    )
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    task_id: Mapped[Optional[int]] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class CharacterFaceEmbedding(Base):
    """Revision-bound face anchor. ``embedding`` is float32 little-endian."""

    __tablename__ = "character_face_embeddings"
    __table_args__ = (
        UniqueConstraint(
            "character_id", "sheet_revision", "source_view_id", "source_asset_sha256", "model",
            name="uq_embedding_revision_source_model",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("characters.id", ondelete="CASCADE"), nullable=False
    )
    sheet_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    source_view_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("character_views.id")
    )
    source_asset_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    dim: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    endian: Mapped[str] = mapped_column(String(8), nullable=False, default="little")
    embedding: Mapped[Optional[bytes]] = mapped_column(LargeBinary)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    quality: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class TaskLease(Base):
    """Atomic occupancy + fencing for a logical operation."""

    __tablename__ = "task_leases"

    operation_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    task_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tasks.id"))
    resource_type: Mapped[str] = mapped_column(String(40), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sheet_revision: Mapped[Optional[int]] = mapped_column(Integer)
    operation: Mapped[str] = mapped_column(String(80), nullable=False)
    worker_id: Mapped[Optional[str]] = mapped_column(String(64))
    lease_token: Mapped[Optional[str]] = mapped_column(String(64))
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[Optional[datetime]] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="leased")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    provider_request_id: Mapped[Optional[str]] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class AssetProvenance(Base):
    """Immutable provenance record for every generated media asset.

    Exactly one owner FK (project/episode/storyboard/character) is non-null,
    enforced by a DB CHECK constraint.
    """

    __tablename__ = "asset_provenance"
    __table_args__ = (
        CheckConstraint(
            "((project_id IS NOT NULL) + (episode_id IS NOT NULL) + "
            "(storyboard_id IS NOT NULL) + (character_id IS NOT NULL)) = 1",
            name="ck_asset_provenance_single_owner",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    artifact_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project_id: Mapped[Optional[int]] = mapped_column(Integer)
    episode_id: Mapped[Optional[int]] = mapped_column(Integer)
    storyboard_id: Mapped[Optional[int]] = mapped_column(Integer)
    character_id: Mapped[Optional[int]] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    url: Mapped[Optional[str]] = mapped_column(String(1000))
    generator: Mapped[str] = mapped_column(String(120), nullable=False)
    capability_profile_version: Mapped[Optional[str]] = mapped_column(String(64))
    generation_token: Mapped[Optional[int]] = mapped_column(Integer)
    task_id: Mapped[Optional[int]] = mapped_column(Integer)
    ref_sheet_revision: Mapped[Optional[int]] = mapped_column(Integer)
    ref_sheet_view_id: Mapped[Optional[str]] = mapped_column(String(36))
    ref_upload_id: Mapped[Optional[str]] = mapped_column(String(36))
    ref_asset_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    ref_kind: Mapped[Optional[str]] = mapped_column(String(20))
    asset_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stale_reason: Mapped[Optional[str]] = mapped_column(String(300))
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    # P0-C: structured payload/profile/compose metadata (never wire/secret/data URI).
    metadata_json: Mapped[Optional[dict]] = mapped_column("metadata", JSON)


class ProviderCapabilityProfile(Base):
    """Immutable verified/draft provider capability contract (P0-C §6.3).

    ``X = max_request_body_bytes``, ``Y = max_single_wire_bytes``,
    ``Z = max_reference_images`` are only ever sourced from a verified profile;
    the code never guesses them or truncates with ``[:4]/[:5]``.
    """

    __tablename__ = "provider_capability_profiles"

    version: Mapped[str] = mapped_column(String(96), primary_key=True)
    provider: Mapped[str] = mapped_column(String(60), nullable=False)
    service_type: Mapped[str] = mapped_column(String(10), nullable=False)  # image/video
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    endpoint_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="draft")
    accepts_reference_images: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    accepts_data_uri: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    max_reference_images: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_single_wire_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    max_request_body_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    combined_input_mode: Mapped[str] = mapped_column(String(20), nullable=False)
    seed: Mapped[Optional[int]] = mapped_column(Integer)
    max_parallel_requests: Mapped[Optional[int]] = mapped_column(Integer)
    min_start_interval_ms: Mapped[Optional[int]] = mapped_column(Integer)
    probe_results: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    retired_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class GenerationAttempt(Base):
    """Per-operation attempt / idempotency ledger (P0-C §6.4)."""

    __tablename__ = "generation_attempts"
    __table_args__ = (
        UniqueConstraint("operation_key", "attempt", name="uq_attempt_operation_attempt"),
        UniqueConstraint("idempotency_key", name="uq_attempt_idempotency"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation_key: Mapped[str] = mapped_column(
        String(200), ForeignKey("task_leases.operation_key"), nullable=False
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    provider_request_id: Mapped[Optional[str]] = mapped_column(String(120))
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="prepared")
    request_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    wire_bytes: Mapped[Optional[int]] = mapped_column(Integer)
    error_code: Mapped[Optional[str]] = mapped_column(String(60))
    billed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    next_poll_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_polled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    reconcile_reason: Mapped[Optional[str]] = mapped_column(String(120))
    retry_after_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class MediaArtifactRef(Base):
    """Per-ref (kept/dropped) row for an output artifact (P0-C §6.6)."""

    __tablename__ = "media_artifact_refs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    artifact_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("asset_provenance.artifact_id", ondelete="CASCADE"),
        nullable=False,
    )
    character_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("characters.id")
    )
    ref_sheet_revision: Mapped[Optional[int]] = mapped_column(Integer)
    ref_sheet_view_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("character_views.id")
    )
    ref_upload_id: Mapped[Optional[str]] = mapped_column(String(36))
    source_artifact_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("asset_provenance.artifact_id")
    )
    ref_asset_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    ref_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    disposition: Mapped[str] = mapped_column(String(10), nullable=False)
    drop_reason: Mapped[Optional[str]] = mapped_column(String(60))
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


__all__ = [
    "CharacterView",
    "CharacterFaceEmbedding",
    "TaskLease",
    "AssetProvenance",
    "ProviderCapabilityProfile",
    "GenerationAttempt",
    "MediaArtifactRef",
]
