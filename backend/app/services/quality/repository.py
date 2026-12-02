"""Persistence helpers for final-media quality reports."""

from __future__ import annotations

from typing import Any, Mapping, NamedTuple, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.quality_production import (
    ArtifactVersion,
    FinalMediaReportRecord,
    ProductionJob,
    QualityFindingRecord,
)
from ..production.contracts import FinalMediaReport


class ValidatedFinalReport(NamedTuple):
    """A selected report row with its validated artifact and payload."""

    record: FinalMediaReportRecord
    artifact: ArtifactVersion
    report: FinalMediaReport


def _raw_report_matches_canonical(
    raw_report: Any, report: FinalMediaReport
) -> bool:
    """Reject persisted provenance values that model validation would rewrite."""
    if not isinstance(raw_report, Mapping):
        return False
    canonical = {
        "job_id": report.job_id,
        "artifact_version_id": report.artifact_version_id,
        "domain": report.domain.value,
        "delivery_score": report.delivery_score,
        "hard_gates_passed": report.hard_gates_passed,
        "publishable": report.publishable,
    }
    for key, expected in canonical.items():
        if key not in raw_report:
            return False
        raw_value = raw_report[key]
        if type(raw_value) is not type(expected) or raw_value != expected:
            return False
    return True


async def store_final_report(
    db: AsyncSession,
    report: FinalMediaReport,
    *,
    job_publishable_override: Optional[bool] = None,
) -> FinalMediaReport:
    """Store a report and all of its findings in one committed transaction."""
    if not isinstance(report, FinalMediaReport):
        report = FinalMediaReport.model_validate(report)
    # Pydantic models are mutable after construction.  Revalidate a fresh
    # serialised snapshot immediately before persistence so derived
    # ``publishable`` cannot be forged by mutating findings or flags in memory.
    report = FinalMediaReport.model_validate(report.model_dump(mode="json"))

    job = await db.get(ProductionJob, report.job_id)
    if job is None:
        raise ValueError("production job not found")
    artifact = await db.get(ArtifactVersion, report.artifact_version_id)
    if artifact is None:
        raise ValueError("artifact version not found")
    if artifact.job_id != report.job_id:
        raise ValueError("artifact does not belong to production job")

    payload = report.model_dump(mode="json")
    record = FinalMediaReportRecord(
        job_id=report.job_id,
        artifact_version_id=report.artifact_version_id,
        report=payload,
        delivery_score=report.delivery_score,
        hard_gates_passed=report.hard_gates_passed,
        publishable=report.publishable,
    )
    db.add(record)
    for finding in report.findings:
        finding_payload = finding.model_dump(mode="json")
        db.add(
            QualityFindingRecord(
                job_id=report.job_id,
                artifact_version_id=report.artifact_version_id,
                shot_id=finding.shot_id,
                code=finding.code,
                severity=finding.severity.value,
                detector=finding.detector,
                payload=finding_payload,
                blocks_publish=finding.blocks_publish,
            )
        )

    # The persisted report is the only source of the job-level publish flag.
    job.publishable = bool(
        report.publishable
        and (
            True
            if job_publishable_override is None
            else job_publishable_override
        )
    )
    await db.flush()
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return report


async def latest_final_report_evidence(
    db: AsyncSession, job: ProductionJob
) -> Optional[ValidatedFinalReport]:
    """Return the newest current report after validating every persisted layer."""
    statement = (
        select(FinalMediaReportRecord, ArtifactVersion)
        .join(
            ArtifactVersion,
            ArtifactVersion.id == FinalMediaReportRecord.artifact_version_id,
        )
        .where(
            FinalMediaReportRecord.job_id == job.id,
            ArtifactVersion.job_id == FinalMediaReportRecord.job_id,
            ArtifactVersion.is_stale.is_(False),
            ArtifactVersion.is_current.is_(True),
        )
        .order_by(FinalMediaReportRecord.created_at.desc(), FinalMediaReportRecord.id.desc())
        .limit(1)
    )
    selected = (await db.execute(statement)).one_or_none()
    if selected is None:
        return None
    record, artifact = selected
    try:
        report = FinalMediaReport.model_validate(record.report)
    except Exception:
        # A malformed persisted payload must never be treated as publishable.
        raise ValueError("stored final media report is invalid") from None

    report_domain = report.domain.value
    if (
        not _raw_report_matches_canonical(record.report, report)
        or record.delivery_score != record.report.get("delivery_score")
        or record.hard_gates_passed is not record.report.get("hard_gates_passed")
        or record.publishable is not record.report.get("publishable")
        or record.job_id != job.id
        or record.artifact_version_id != artifact.id
        or artifact.job_id != job.id
        or not artifact.is_current
        or artifact.is_stale
        or report.job_id != job.id
        or report.artifact_version_id != artifact.id
        or report_domain != job.domain
        or record.delivery_score != report.delivery_score
        or bool(record.hard_gates_passed) != report.hard_gates_passed
        or bool(record.publishable) != report.publishable
    ):
        raise ValueError("stored final media report has invalid provenance")
    return ValidatedFinalReport(record=record, artifact=artifact, report=report)


async def latest_final_report(
    db: AsyncSession, job_id: str
) -> Optional[FinalMediaReport]:
    """Return validated evidence reconciled with the job's current review gate."""
    job = await db.get(ProductionJob, str(job_id))
    if job is None:
        return None
    selected = await latest_final_report_evidence(db, job)
    if selected is None:
        return None
    # Validate the persisted report unchanged above, then return a detached
    # readiness view. A later review may clear the job flag while the measured
    # report remains valid evidence; that report must not re-open publication.
    return selected.report.model_copy(
        deep=True,
        update={
            "publishable": bool(selected.report.publishable and job.publishable),
        },
    )


__all__ = [
    "ValidatedFinalReport",
    "latest_final_report",
    "latest_final_report_evidence",
    "store_final_report",
]
