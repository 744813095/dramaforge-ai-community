"""Pydantic schemas for character-consistency P0-C media artifacts (§5.1).

Canonical output contract for first-frame / video / composed media artifacts,
per-ref provenance rows, and storyboard media state. These never surface a
provider secret, ``Authorization`` header, data URI, full wire body, or full
prompt — only structured metadata summaries.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from .character_consistency import TaskAcceptedOut

# --------------------------------------------------------------------------- #
# Fixed enums (§1.3)
# --------------------------------------------------------------------------- #
ArtifactKind = Literal[
    "character_portrait", "sheet_view", "first_frame", "video", "composed_video"
]
RefKind = Literal["sheet_view", "upload", "previous_frame", "source_artifact"]
RefDisposition = Literal["kept", "dropped"]
ArtifactOwnerType = Literal["project", "episode", "storyboard", "character"]
QCStatus = Literal[
    "qc_pending", "qc_passed", "qc_passed_override", "qc_failed", "qc_needs_human"
]

ARTIFACT_KINDS: tuple[str, ...] = (
    "character_portrait", "sheet_view", "first_frame", "video", "composed_video",
)


class _OrmModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --------------------------------------------------------------------------- #
# Output schemas (§5.1)
# --------------------------------------------------------------------------- #
class MediaArtifactRefOut(_OrmModel):
    id: int
    artifact_id: str
    character_id: Optional[int] = None
    ref_kind: RefKind
    ref_sheet_revision: Optional[int] = None
    ref_sheet_view_id: Optional[str] = None
    ref_upload_id: Optional[str] = None
    source_artifact_id: Optional[str] = None
    ref_asset_sha256: str
    disposition: RefDisposition
    drop_reason: Optional[str] = None
    position: int


class MediaArtifactOut(BaseModel):
    artifact_id: str
    kind: ArtifactKind
    owner_type: ArtifactOwnerType
    owner_id: int
    url: Optional[str] = None
    generator: str
    capability_profile_version: Optional[str] = None
    generation_token: Optional[int] = None
    task_id: Optional[int] = None
    asset_sha256: Optional[str] = None
    is_current: bool
    is_stale: bool
    stale_reason: Optional[str] = None
    generated_at: datetime
    metadata: Optional[dict] = None


class MediaArtifactSummaryOut(BaseModel):
    """Redacted artifact projection for the artifact router (Batch 2).

    Deliberately omits ``url`` / ``data_uri`` / ``wire_bytes`` / ``prompt`` and
    any provider secret — only structured provenance summary fields survive.
    """

    id: str
    kind: str
    source_op: Optional[str] = None
    refs_count: int = 0
    refs_hash: Optional[str] = None
    status: str
    created_at: datetime
    finalized_at: Optional[str] = None


class MediaArtifactProvenanceOut(BaseModel):
    artifact: MediaArtifactOut
    refs: List[MediaArtifactRefOut] = Field(default_factory=list)
    fresh: bool
    freshness_failures: List[str] = Field(default_factory=list)


class StoryboardArtifactListOut(BaseModel):
    storyboard_id: int
    media_generation_token: int
    current: Dict[str, Optional[MediaArtifactOut]] = Field(default_factory=dict)
    history: List[MediaArtifactOut] = Field(default_factory=list)


class CharacterRevisionOut(BaseModel):
    character_id: int
    sheet_revision: int
    sheet_phase: str


class StoryboardMediaStateOut(BaseModel):
    first_frame_artifact_id: Optional[str] = None
    video_artifact_id: Optional[str] = None
    composed_artifact_id: Optional[str] = None
    first_frame_fresh: bool = False
    video_fresh: bool = False
    composed_fresh: bool = False
    qc_status: QCStatus = "qc_pending"
    qc_attempts: int = 0
    character_revisions: List[CharacterRevisionOut] = Field(default_factory=list)


class MediaTaskAcceptedOut(TaskAcceptedOut):
    storyboard_id: int
    media_generation_token: int
    operation_key: str


__all__ = [
    "ArtifactKind",
    "RefKind",
    "RefDisposition",
    "ArtifactOwnerType",
    "QCStatus",
    "ARTIFACT_KINDS",
    "MediaArtifactRefOut",
    "MediaArtifactOut",
    "MediaArtifactSummaryOut",
    "MediaArtifactProvenanceOut",
    "StoryboardArtifactListOut",
    "CharacterRevisionOut",
    "StoryboardMediaStateOut",
    "MediaTaskAcceptedOut",
]
