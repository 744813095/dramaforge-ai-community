"""Shared persistence records for versioned quality production workflows."""

from datetime import datetime
from typing import Optional
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


def new_uuid() -> str:
    return str(uuid4())


class ProductionJob(Base):
    __tablename__ = "production_jobs"
    __table_args__ = (
        UniqueConstraint(
            "domain",
            "owner_id",
            "current_marker",
            name="uq_production_job_current_owner",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    domain: Mapped[str] = mapped_column(String(32), index=True)
    owner_id: Mapped[str] = mapped_column(String(100), index=True)
    current_stage: Mapped[Optional[str]] = mapped_column(String(50), index=True)
    input_signature: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    current_marker: Mapped[Optional[int]] = mapped_column(
        Integer,
        Computed("CASE WHEN is_current THEN 1 ELSE NULL END"),
    )
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False)
    publishable: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    metadata_json: Mapped[Optional[dict]] = mapped_column("metadata", JSON)
    error_code: Mapped[Optional[str]] = mapped_column(String(100))
    error_context: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class ArtifactVersion(Base):
    __tablename__ = "artifact_versions"
    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "kind",
            "shot_id",
            "current_marker",
            name="uq_artifact_current_shot_slot",
        ),
        UniqueConstraint(
            "job_id",
            "kind",
            "global_marker",
            "current_marker",
            name="uq_artifact_current_global_slot",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    job_id: Mapped[str] = mapped_column(ForeignKey("production_jobs.id"), index=True)
    shot_id: Mapped[Optional[str]] = mapped_column(String(100), index=True)
    kind: Mapped[str] = mapped_column(String(50), index=True)
    parent_version_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("artifact_versions.id")
    )
    provider: Mapped[Optional[str]] = mapped_column(String(50))
    model: Mapped[Optional[str]] = mapped_column(String(100))
    model_version: Mapped[Optional[str]] = mapped_column(String(100))
    prompt: Mapped[Optional[str]] = mapped_column(Text)
    negative_prompt: Mapped[Optional[str]] = mapped_column(Text)
    parameters: Mapped[Optional[dict]] = mapped_column(JSON)
    reference_assets: Mapped[Optional[list]] = mapped_column(JSON)
    dependency_ids: Mapped[Optional[list]] = mapped_column(JSON)
    path: Mapped[str] = mapped_column(String(1000))
    media_fingerprint: Mapped[Optional[str]] = mapped_column(String(64))
    estimated_cost: Mapped[Optional[float]] = mapped_column(Float)
    actual_cost: Mapped[Optional[float]] = mapped_column(Float)
    retry_reason: Mapped[Optional[str]] = mapped_column(String(200))
    quality_report: Mapped[Optional[dict]] = mapped_column(JSON)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    current_marker: Mapped[Optional[int]] = mapped_column(
        Integer,
        Computed("CASE WHEN is_current THEN 1 ELSE NULL END"),
    )
    global_marker: Mapped[Optional[int]] = mapped_column(
        Integer,
        Computed("CASE WHEN shot_id IS NULL THEN 1 ELSE NULL END"),
    )
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    status: Mapped[str] = mapped_column(String(32), default="generated", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class QualityFindingRecord(Base):
    __tablename__ = "quality_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    job_id: Mapped[str] = mapped_column(ForeignKey("production_jobs.id"), index=True)
    artifact_version_id: Mapped[str] = mapped_column(
        ForeignKey("artifact_versions.id"), index=True
    )
    shot_id: Mapped[Optional[str]] = mapped_column(String(100), index=True)
    code: Mapped[str] = mapped_column(String(100), index=True)
    severity: Mapped[str] = mapped_column(String(20))
    detector: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(JSON)
    blocks_publish: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ReviewItemRecord(Base):
    __tablename__ = "review_items"
    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "current_artifact_id",
            "pending_marker",
            name="uq_review_pending_artifact",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    job_id: Mapped[str] = mapped_column(ForeignKey("production_jobs.id"), index=True)
    shot_id: Mapped[Optional[str]] = mapped_column(String(100), index=True)
    current_artifact_id: Mapped[str] = mapped_column(String(36))
    candidate_artifact_ids: Mapped[list] = mapped_column(JSON, default=list)
    finding_ids: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    pending_marker: Mapped[Optional[int]] = mapped_column(
        Integer,
        Computed("CASE WHEN status = 'pending' THEN 1 ELSE NULL END"),
    )
    retry_count: Mapped[int] = mapped_column(default=0)
    accumulated_cost: Mapped[float] = mapped_column(Float, default=0)
    last_failure_reason: Mapped[Optional[str]] = mapped_column(Text)
    resume_from: Mapped[str] = mapped_column(String(50))
    resolution: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class FinalMediaReportRecord(Base):
    __tablename__ = "final_media_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    job_id: Mapped[str] = mapped_column(ForeignKey("production_jobs.id"), index=True)
    artifact_version_id: Mapped[str] = mapped_column(
        ForeignKey("artifact_versions.id"), index=True
    )
    report: Mapped[dict] = mapped_column(JSON)
    delivery_score: Mapped[int] = mapped_column()
    hard_gates_passed: Mapped[bool] = mapped_column(Boolean)
    publishable: Mapped[bool] = mapped_column(Boolean, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
