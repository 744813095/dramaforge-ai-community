"""Pydantic v3 schemas for character-consistency P0-B (接口层).

Central home for the input/output/error models described in the P0-B spec §3.
Route files no longer declare ad-hoc ``BaseModel`` for these domains so the
OpenAPI contract stays verifiable.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- #
# Fixed enums (as Literal aliases; keep string values canonical, no passthrough)
# --------------------------------------------------------------------------- #
ViewType = Literal["front", "side", "back", "face45"]
SheetPhase = Literal[
    "none", "queued", "generating", "pending_confirm", "confirmed", "failed"
]
ViewState = Literal[
    "candidate", "accepted", "historical", "rejected", "stale_dependency", "failed"
]
FacePresenceStatus = Literal["unchecked", "pending", "detected", "no_face", "unavailable"]
FaceAnchorStatus = Literal["none", "pending", "partial_ready", "ready", "unavailable"]
EmbeddingStatus = Literal["pending", "ready", "extract_failed", "unavailable", "invalid"]
TaskStatus = Literal[
    "pending", "leased", "processing", "completed", "failed", "dead", "cancelled"
]

VIEW_TYPES: tuple[str, ...] = ("front", "side", "back", "face45")
REQUIRED_VIEWS = 4


# --------------------------------------------------------------------------- #
# Input schemas (§3.2)
# --------------------------------------------------------------------------- #
class CharacterSheetUpdate(BaseModel):
    """Base double-CAS body: business revision + parent row version."""

    expected_sheet_revision: int = Field(..., ge=0)
    expected_row_version: int = Field(..., ge=0)


class CharacterVersionRef(BaseModel):
    character_id: int = Field(..., gt=0)
    expected_sheet_revision: int = Field(..., ge=0)
    expected_row_version: int = Field(..., ge=0)


class CharacterUpdate(CharacterSheetUpdate):
    name: Optional[str] = None
    role_type: Optional[str] = None
    role_description: Optional[str] = None
    appearance: Optional[str] = None
    personality: Optional[str] = None
    motivation: Optional[str] = None
    conflict: Optional[str] = None
    catchphrase: Optional[str] = None
    image_prompt: Optional[str] = None
    voice_style: Optional[str] = None
    costume: Optional[str] = None
    hairstyle: Optional[str] = None
    accessories: Optional[str] = None


class CharacterDeleteRequest(CharacterSheetUpdate):
    reason: Optional[str] = Field(None, max_length=500)


class AppearanceRegenerateRequest(CharacterSheetUpdate):
    pass


class CharacterImageRequest(CharacterSheetUpdate):
    prompt: Optional[str] = Field(None, max_length=4000)


class CharacterBatchMutationRequest(BaseModel):
    targets: List[CharacterVersionRef] = Field(..., min_length=1)


class ProjectDeleteRequest(BaseModel):
    character_targets: List[CharacterVersionRef] = Field(default_factory=list)
    reason: Optional[str] = Field(None, max_length=500)


class CharacterViewsGenerateRequest(CharacterSheetUpdate):
    retry_failed: bool = False


class CharacterViewAcceptRequest(CharacterSheetUpdate):
    expected_view_row_version: int = Field(..., ge=0)


class CharacterViewRejectRequest(CharacterSheetUpdate):
    expected_view_row_version: int = Field(..., ge=0)
    reason: str = Field(..., min_length=1, max_length=500)


class CharacterLockRequest(CharacterSheetUpdate):
    pass


class CharacterUnlockRequest(CharacterSheetUpdate):
    reason: Optional[str] = Field(None, max_length=500)


class EmbeddingRegenerateRequest(CharacterSheetUpdate):
    pass


# --------------------------------------------------------------------------- #
# Output schemas (§3.3)
# --------------------------------------------------------------------------- #
class _OrmModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CharacterViewOut(_OrmModel):
    id: str
    character_id: int
    sheet_revision: int
    view_type: ViewType
    attempt: int
    state: ViewState
    based_on_view_id: Optional[str] = None
    artifact_id: Optional[str] = None
    url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    asset_sha256: Optional[str] = None
    face_presence_status: FacePresenceStatus
    row_version: int
    task_id: Optional[int] = None
    created_at: datetime
    decided_at: Optional[datetime] = None
    prompt: Optional[str] = None


class CharacterViewThumbnailOut(_OrmModel):
    id: str
    view_type: ViewType
    state: ViewState
    thumbnail_url: Optional[str] = None
    face_presence_status: FacePresenceStatus
    row_version: int


class CharacterViewSummarySlotOut(BaseModel):
    view_type: ViewType
    current: Optional[CharacterViewThumbnailOut] = None
    candidate: Optional[CharacterViewThumbnailOut] = None
    history_count: int


class CharacterViewSlotOut(BaseModel):
    view_type: ViewType
    current: Optional[CharacterViewOut] = None
    candidate: Optional[CharacterViewOut] = None
    history: List[CharacterViewOut] = Field(default_factory=list)
    history_count: int


class CharacterViewsOut(BaseModel):
    character_id: int
    sheet_revision: int
    sheet_row_version: int
    sheet_phase: SheetPhase
    views: Dict[str, CharacterViewSlotOut]


class CharacterOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    role_type: Optional[str] = None
    age: Optional[str] = None
    role_description: Optional[str] = None
    appearance: Optional[str] = None
    personality: Optional[str] = None
    motivation: Optional[str] = None
    conflict: Optional[str] = None
    satisfaction_role: Optional[str] = None
    catchphrase: Optional[str] = None
    image_url: Optional[str] = None
    image_preview_url: str = ""
    image_prompt: Optional[str] = None
    voice_style: Optional[str] = None
    costume: Optional[str] = None
    hairstyle: Optional[str] = None
    accessories: Optional[str] = None
    sheet_phase: SheetPhase = "none"
    sheet_revision: int = 0
    sheet_row_version: int = 0
    face_anchor_status: FaceAnchorStatus = "none"
    sheet_locked_at: Optional[datetime] = None
    views_summary: Dict[str, CharacterViewSummarySlotOut] = Field(default_factory=dict)
    reference_group: Optional[dict] = None


class CharacterDetailOut(CharacterOut):
    views: Dict[str, CharacterViewSlotOut] = Field(default_factory=dict)


class FaceEmbeddingOut(BaseModel):
    id: int
    character_id: int
    sheet_revision: int
    source_view_id: Optional[str] = None
    source_view_type: Optional[ViewType] = None
    source_asset_sha256: Optional[str] = None
    model: str
    dim: int
    endian: Literal["little"]
    status: EmbeddingStatus
    quality: Optional[dict] = None
    embedding_present: bool
    created_at: datetime


class FaceEmbeddingStatusOut(BaseModel):
    character_id: int
    sheet_revision: int
    face_anchor_status: FaceAnchorStatus
    model: str
    anchors: List[FaceEmbeddingOut] = Field(default_factory=list)


class LeaseSummaryOut(BaseModel):
    operation_key: str
    status: str
    worker_id: Optional[str] = None
    lease_epoch: int
    lease_until: Optional[datetime] = None


class TaskAcceptedOut(BaseModel):
    task_id: int
    status: Literal["pending", "leased", "processing"]
    task_type: str
    character_id: Optional[int] = None
    sheet_revision: Optional[int] = None
    sheet_row_version: Optional[int] = None


class TaskOut(BaseModel):
    id: int
    task_type: str
    task_name: str
    status: TaskStatus
    progress: int = Field(..., ge=0, le=100)
    total_steps: int
    checkpoint: Optional[dict] = None
    result: Optional[dict] = None
    error_message: Optional[str] = None
    leases: List[LeaseSummaryOut] = Field(default_factory=list)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class CharacterViewDecisionOut(BaseModel):
    character_id: int
    sheet_revision: int
    sheet_row_version: int
    view: CharacterViewOut
    invalidated_view_ids: List[str] = Field(default_factory=list)


class CharacterUnlockOut(BaseModel):
    character_id: int
    sheet_revision: int
    sheet_row_version: int
    sheet_phase: SheetPhase
    stale_artifact_count: int
    affected_storyboard_count: int
    cleared_current_count: int


class CharacterImageOut(BaseModel):
    character_id: int
    image_url: Optional[str] = None
    image_preview_url: str = ""
    image_prompt: Optional[str] = None
    artifact_id: Optional[str] = None
    asset_sha256: Optional[str] = None
    sheet_revision: int
    sheet_row_version: int


class ErrorResponse(BaseModel):
    error_id: Optional[str] = None
    code: str
    message: str
    retryable: bool = False
    task_id: Optional[int] = None
    details: dict = Field(default_factory=dict)


__all__ = [
    "ViewType",
    "SheetPhase",
    "ViewState",
    "FacePresenceStatus",
    "FaceAnchorStatus",
    "EmbeddingStatus",
    "TaskStatus",
    "VIEW_TYPES",
    "REQUIRED_VIEWS",
    "CharacterSheetUpdate",
    "CharacterVersionRef",
    "CharacterUpdate",
    "CharacterDeleteRequest",
    "AppearanceRegenerateRequest",
    "CharacterImageRequest",
    "CharacterBatchMutationRequest",
    "ProjectDeleteRequest",
    "CharacterViewsGenerateRequest",
    "CharacterViewAcceptRequest",
    "CharacterViewRejectRequest",
    "CharacterLockRequest",
    "CharacterUnlockRequest",
    "EmbeddingRegenerateRequest",
    "CharacterViewOut",
    "CharacterViewThumbnailOut",
    "CharacterViewSummarySlotOut",
    "CharacterViewSlotOut",
    "CharacterViewsOut",
    "CharacterOut",
    "CharacterDetailOut",
    "FaceEmbeddingOut",
    "FaceEmbeddingStatusOut",
    "LeaseSummaryOut",
    "TaskAcceptedOut",
    "TaskOut",
    "CharacterViewDecisionOut",
    "CharacterUnlockOut",
    "CharacterImageOut",
    "ErrorResponse",
]
