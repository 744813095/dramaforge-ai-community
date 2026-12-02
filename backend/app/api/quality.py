"""HTTP API for final media reports and exception review actions."""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.quality_production import ProductionJob
from ..services.production.reviews import (
    ReviewActionValidationError,
    ReviewConflictError,
    ReviewNotFoundError,
    ReviewValidationError,
    list_reviews,
    public_payload,
    resolve_review,
    review_payload,
)
from ..services.quality.repository import latest_final_report_evidence


router = APIRouter(prefix="/api/quality", tags=["quality"])


class ReviewActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["accept", "regenerate", "switch_model", "edit_prompt", "abandon"]
    artifact_version_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    prompt: Optional[str] = Field(default=None, max_length=12000)
    provider_config_id: Optional[int] = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_action_payload(self):
        if self.action == "accept" and not self.artifact_version_id:
            raise ValueError("accept requires artifact_version_id")
        if self.action == "edit_prompt" and not (self.prompt or "").strip():
            raise ValueError("edit_prompt requires prompt")
        if self.action == "switch_model" and self.provider_config_id is None:
            raise ValueError("switch_model requires provider_config_id")
        if self.prompt and any(
            ord(character) < 32 and character not in "\n\r\t"
            for character in self.prompt
        ):
            raise ValueError("prompt contains unsupported characters")

        supplied = {
            "artifact_version_id": self.artifact_version_id is not None,
            "prompt": self.prompt is not None,
            "provider_config_id": self.provider_config_id is not None,
        }
        allowed = {
            "accept": {"artifact_version_id"},
            "edit_prompt": {"prompt"},
            "switch_model": {"provider_config_id"},
            "regenerate": set(),
            "abandon": set(),
        }[self.action]
        if any(is_present and name not in allowed for name, is_present in supplied.items()):
            raise ValueError("action contains an unsupported override")
        return self


@router.get("/jobs/{job_id}/final-report")
async def get_final_report(job_id: str, db: AsyncSession = Depends(get_db)):
    if not job_id or len(job_id) > 100:
        raise HTTPException(404, "production job not found")
    job = await db.get(ProductionJob, job_id)
    if job is None:
        raise HTTPException(404, "production job not found")
    try:
        selected = await latest_final_report_evidence(db, job)
    except ValueError:
        raise HTTPException(409, "stored final media report is invalid") from None
    if selected is None:
        raise HTTPException(404, "final media report not found")
    payload = selected.report.model_dump(mode="json")
    payload["publishable"] = bool(selected.report.publishable and job.publishable)
    return public_payload(payload)


@router.get("/review-items")
async def get_review_items(
    status: Optional[
        Literal["pending", "accepted", "regenerate_requested", "abandoned"]
    ] = Query(default=None),
    domain: Optional[Literal["comic", "knowledge_video"]] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    db: AsyncSession = Depends(get_db),
):
    try:
        reviews = await list_reviews(
            db, status=status, domain=domain, limit=limit, offset=offset
        )
        return [await review_payload(db, review) for review in reviews]
    except ReviewValidationError:
        raise HTTPException(409, "stored review item is invalid") from None


@router.post("/review-items/{review_id}/actions")
async def act_on_review_item(
    review_id: str,
    body: ReviewActionRequest,
    db: AsyncSession = Depends(get_db),
):
    try:
        review = await resolve_review(
            db,
            review_id,
            body.action,
            artifact_version_id=body.artifact_version_id,
            prompt=body.prompt,
            provider_config_id=body.provider_config_id,
        )
        return await review_payload(db, review)
    except ReviewNotFoundError:
        raise HTTPException(404, "review item not found") from None
    except ReviewActionValidationError:
        raise HTTPException(422, "review action is invalid") from None
    except ReviewValidationError:
        raise HTTPException(409, "stored review item is invalid") from None
    except ReviewConflictError:
        raise HTTPException(409, "review item has already been resolved") from None


__all__ = ["ReviewActionRequest", "router"]
