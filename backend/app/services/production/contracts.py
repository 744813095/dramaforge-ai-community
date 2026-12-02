from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, computed_field, model_validator


class Domain(str, Enum):
    COMIC = "comic"
    KNOWLEDGE_VIDEO = "knowledge_video"


class ProductionStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    QUALITY_CHECK = "quality_check"
    RETRYING = "retrying"
    REVIEW_REQUIRED = "review_required"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class FindingSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    BLOCKING = "blocking"


class QualityPolicy(BaseModel):
    pass_score: float = 80
    repair_floor: float = 65
    max_content_attempts: int = 3
    required_capabilities: list[str] = Field(default_factory=list)
    blocking_codes: list[str] = Field(default_factory=list)


class SourceClaim(BaseModel):
    claim_id: str
    statement: str
    source_url: str
    source_name: str
    retrieved_at: str
    scope: str = ""


class ShotPackage(BaseModel):
    domain: Domain
    job_id: str
    shot_id: str
    shot_number: int = Field(ge=1)
    intent: str = Field(min_length=1)
    visual_type: str = Field(min_length=1)
    visual_prompt: str = Field(min_length=1)
    negative_prompt: str = ""
    reference_assets: list[str] = Field(default_factory=list)
    spoken_text: str = ""
    caption_text: str = ""
    on_screen_text: str = ""
    duration_policy: Literal["audio_driven", "declared_beat"]
    audio_intent: dict[str, Any] = Field(default_factory=dict)
    quality_policy: QualityPolicy
    source_claims: list[SourceClaim] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_knowledge_sources(self):
        if self.domain == Domain.KNOWLEDGE_VIDEO and not self.source_claims:
            raise ValueError("knowledge_video ShotPackage requires source_claims")
        return self


class QualityFinding(BaseModel):
    code: str
    severity: FindingSeverity
    domain: Domain
    shot_id: Optional[str] = None
    time_range: Optional[tuple[float, float]] = None
    detector: str
    score: Optional[float] = None
    threshold: Optional[float] = None
    message: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    suggested_action: str = ""
    blocks_publish: bool = False

    @model_validator(mode="after")
    def blocking_severity_blocks(self):
        if self.severity == FindingSeverity.BLOCKING:
            self.blocks_publish = True
        return self


class CaptionEvidence(BaseModel):
    burned: bool
    spoken_duration: float = Field(ge=0)
    covered_duration: float = Field(ge=0)
    safe_region_ok: bool
    cue_count: int = Field(default=0, ge=0)
    manifest_path: Optional[str] = None

    @computed_field
    @property
    def coverage(self) -> float:
        if self.spoken_duration == 0:
            return 1.0
        return round(min(1.0, self.covered_duration / self.spoken_duration), 4)


class FinalMediaReport(BaseModel):
    job_id: str
    artifact_version_id: str
    domain: Domain
    media: dict[str, Any]
    captions: CaptionEvidence
    findings: list[QualityFinding]
    dimensions: dict[str, float]
    delivery_score: int = Field(ge=0, le=100)
    grade: Literal["A", "B", "C", "D"]
    hard_gates_passed: bool
    publishable: bool
    detector_versions: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def derive_publishable(self):
        self.publishable = (
            self.hard_gates_passed
            and self.delivery_score >= 82
            and not any(finding.blocks_publish for finding in self.findings)
        )
        return self
