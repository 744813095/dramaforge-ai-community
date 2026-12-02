"""Persistent runs and versioned artifacts for the comic production console."""

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


class ComicProductionRun(Base):
    __tablename__ = "comic_production_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    episode_id: Mapped[int] = mapped_column(Integer, ForeignKey("episodes.id"), index=True)
    task_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("tasks.id"), index=True)
    stage: Mapped[str] = mapped_column(String(20), index=True)
    mode: Mapped[Optional[str]] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    scope: Mapped[str] = mapped_column(String(20), default="missing")
    shot_numbers: Mapped[Optional[list]] = mapped_column(JSON)
    total_count: Mapped[int] = mapped_column(Integer, default=0)
    completed_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    current_item: Mapped[Optional[str]] = mapped_column(String(300))
    progress: Mapped[int] = mapped_column(Integer, default=0)
    input_signature: Mapped[Optional[str]] = mapped_column(String(64))
    parameters: Mapped[Optional[dict]] = mapped_column(JSON)
    output_summary: Mapped[Optional[dict]] = mapped_column(JSON)
    error_code: Mapped[Optional[str]] = mapped_column(String(50))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    error_detail: Mapped[Optional[str]] = mapped_column(Text)
    error_context: Mapped[Optional[dict]] = mapped_column(JSON)
    log_events: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    state_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ComicProductionArtifact(Base):
    __tablename__ = "comic_production_artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    episode_id: Mapped[int] = mapped_column(Integer, ForeignKey("episodes.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("comic_production_runs.id"), index=True)
    stage: Mapped[str] = mapped_column(String(20), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    storyboard_id: Mapped[Optional[int]] = mapped_column(Integer)
    shot_number: Mapped[Optional[int]] = mapped_column(Integer)
    url: Mapped[Optional[str]] = mapped_column(String(1000))
    metadata_json: Mapped[Optional[dict]] = mapped_column("metadata", JSON)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    stale_reason: Mapped[Optional[str]] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
