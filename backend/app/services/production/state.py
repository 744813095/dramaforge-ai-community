"""Legal production state transitions and idempotent stage recovery."""

import copy
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.quality_production import ArtifactVersion, ProductionJob
from .errors import ErrorCategory, ProductionError


ALLOWED_TRANSITIONS = {
    "pending": {"running", "failed"},
    "running": {"quality_check", "failed"},
    "quality_check": {"retrying", "review_required", "succeeded", "failed"},
    "retrying": {"running", "review_required", "failed"},
    "review_required": {"retrying", "running", "failed"},
    "succeeded": {"running"},
    "failed": {"running"},
}


class InvalidProductionTransition(RuntimeError):
    """Raised before mutation when a requested status edge is illegal."""


class ConcurrentProductionTransition(RuntimeError):
    """Caller must rollback its Session before retrying or querying again."""


@dataclass(frozen=True)
class StageClaim:
    action: str
    reason: str


# quality_report["stage"] is authoritative. This fallback is deliberately exact,
# so stage ownership never depends on fuzzy artifact-name matching.
_KIND_TO_STAGE = {
    "facts": "facts",
    "fact_package": "facts",
    "source_claims": "facts",
    "image": "visuals",
    "shot_image": "visuals",
    "visual": "visuals",
    "visual_asset": "visuals",
    "shot_video": "visuals",
    "audio": "audio",
    "audio_track": "audio",
    "tts_audio": "audio",
    "voiceover": "audio",
    "caption_manifest": "captions",
    "captions": "captions",
    "subtitle": "captions",
    "subtitle_manifest": "captions",
    "composite_video": "final",
    "composed_video": "final",
    "final_video": "final",
    "quality_report": "quality_check",
}

_REPAIR_STAGE_ALIASES = {
    "visual": "visuals",
    "visuals": "visuals",
    "image": "visuals",
    "images": "visuals",
    "media": "visuals",
    "video": "visuals",
    "audio": "audio",
    "sound": "audio",
    "voiceover": "audio",
    "caption": "captions",
    "captions": "captions",
    "subtitle": "captions",
    "subtitles": "captions",
}
_REPAIR_STAGE_ORDER = {"visuals": 0, "audio": 1, "captions": 2}


def canonical_input_signature(
    domain_inputs: Mapping[str, Any],
    accepted_dependency_fingerprints: Mapping[str, Any],
    policy_version: str,
    provider_parameters: Mapping[str, Any],
    render_parameters: Mapping[str, Any],
) -> str:
    """Hash all stage inputs using stable, Unicode-preserving canonical JSON."""
    signature_input = {
        "domain_inputs": domain_inputs,
        "accepted_dependency_fingerprints": accepted_dependency_fingerprints,
        "policy_version": policy_version,
        "provider_parameters": provider_parameters,
        "render_parameters": render_parameters,
    }
    payload = json.dumps(
        signature_input,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _dialect_name(db: AsyncSession) -> str:
    return db.get_bind().dialect.name


def _is_sqlite_lock_error(db: AsyncSession, exc: OperationalError) -> bool:
    if _dialect_name(db) != "sqlite":
        return False
    original = getattr(exc, "orig", None)
    error_name = str(getattr(original, "sqlite_errorname", "")).upper()
    error_code = getattr(original, "sqlite_errorcode", None)
    if error_name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
        return True
    if isinstance(error_code, int) and (error_code & 0xFF) in {5, 6}:
        return True
    message = str(original or exc).lower()
    return any(
        marker in message
        for marker in (
            "database is locked",
            "database table is locked",
            "database is busy",
        )
    )


async def _begin_write(db: AsyncSession) -> None:
    if _dialect_name(db) == "sqlite" and not db.in_transaction():
        try:
            await db.execute(text("BEGIN IMMEDIATE"))
        except OperationalError as exc:
            if _is_sqlite_lock_error(db, exc):
                raise ConcurrentProductionTransition(
                    "SQLite database is locked by a concurrent writer"
                ) from exc
            raise


async def _load_job_for_update(db: AsyncSession, job_id: str) -> ProductionJob:
    statement = select(ProductionJob).where(ProductionJob.id == job_id)
    if _dialect_name(db) != "sqlite":
        statement = statement.with_for_update()
    job = await db.scalar(statement.execution_options(populate_existing=True))
    if job is None:
        raise ValueError(f"production job not found: {job_id}")
    return job


async def _transition_locked(
    db: AsyncSession,
    job: ProductionJob,
    target_status: str,
    *,
    expected_status: Optional[str] = None,
) -> None:
    job_id = job.id
    source_status = job.status
    if expected_status is not None and source_status != expected_status:
        raise ConcurrentProductionTransition(
            f"expected job {job_id} in {expected_status}, found {source_status}"
        )
    if target_status not in ALLOWED_TRANSITIONS.get(source_status, set()):
        raise InvalidProductionTransition(
            f"production job {job_id} cannot transition "
            f"from {source_status} to {target_status}"
        )

    try:
        result = await db.execute(
            update(ProductionJob)
            .where(
                ProductionJob.id == job_id,
                ProductionJob.status == source_status,
            )
            .values(status=target_status)
            .execution_options(synchronize_session=False)
        )
    except OperationalError as exc:
        if _is_sqlite_lock_error(db, exc):
            raise ConcurrentProductionTransition(
                f"production job {job_id} is locked by a concurrent writer"
            ) from exc
        raise
    if result.rowcount != 1:
        # BEGIN IMMEDIATE can only acquire its SQLite write lock before a
        # transaction starts. Existing caller transactions therefore rely on
        # this conditional UPDATE as their compare-and-swap guard.
        db.expire(job)
        raise ConcurrentProductionTransition(
            f"production job {job_id} changed while transitioning from {source_status}"
        )
    await db.refresh(job)


def _error_target(error: ProductionError) -> str:
    if error.code in {
        ErrorCategory.BUDGET_EXHAUSTED,
        ErrorCategory.FACT_CONFLICT,
    }:
        return "review_required"
    return "retrying"


def _path_to_error_status(source_status: str, target_status: str) -> List[str]:
    if source_status == target_status:
        return []
    if target_status == "retrying":
        paths = {
            "pending": ["running", "quality_check", "retrying"],
            "running": ["quality_check", "retrying"],
            "quality_check": ["retrying"],
            "review_required": ["retrying"],
            "succeeded": ["running", "quality_check", "retrying"],
            "failed": ["running", "quality_check", "retrying"],
        }
    elif target_status == "review_required":
        paths = {
            "pending": ["running", "quality_check", "review_required"],
            "running": ["quality_check", "review_required"],
            "quality_check": ["review_required"],
            "retrying": ["review_required"],
            "succeeded": ["running", "quality_check", "review_required"],
            "failed": ["running", "quality_check", "review_required"],
        }
    else:
        paths = {}
    path = paths.get(source_status)
    if path is None:
        raise InvalidProductionTransition(
            f"cannot route production error from {source_status} to {target_status}"
        )
    return path


def _structured_repair_stages(context: Mapping[str, Any]) -> List[str]:
    candidates = []
    repair_stage = context.get("repair_stage")
    if isinstance(repair_stage, str):
        candidates.append(repair_stage)

    components = context.get("components")
    if isinstance(components, (list, tuple, set)):
        candidates.extend(item for item in components if isinstance(item, str))

    findings = context.get("findings")
    if isinstance(findings, (list, tuple)):
        for finding in findings:
            if not isinstance(finding, Mapping):
                continue
            for key in ("repair_stage", "component", "stage"):
                value = finding.get(key)
                if isinstance(value, str):
                    candidates.append(value)
            finding_components = finding.get("components")
            if isinstance(finding_components, (list, tuple, set)):
                candidates.extend(
                    item for item in finding_components if isinstance(item, str)
                )

    normalized = {
        _REPAIR_STAGE_ALIASES[candidate.strip().lower()]
        for candidate in candidates
        if candidate.strip().lower() in _REPAIR_STAGE_ALIASES
    }
    return sorted(normalized, key=_REPAIR_STAGE_ORDER.__getitem__)


def _repair_stage_for(error: ProductionError) -> Optional[str]:
    if error.code != ErrorCategory.PUBLISH_GATE_FAILED:
        return None
    repair_stages = _structured_repair_stages(error.context)
    if not repair_stages:
        raise ValueError(
            "publish_gate_failed context must identify a structured repair stage"
        )
    return repair_stages[0]


async def transition_job(
    db: AsyncSession,
    job_id: str,
    target_status: Optional[str] = None,
    *,
    error: Optional[ProductionError] = None,
    expected_status: Optional[str] = None,
) -> ProductionJob:
    """Apply one legal edge, or route a typed error through legal edges."""
    if target_status is not None and error is not None:
        raise TypeError("target_status and error are mutually exclusive")
    if target_status is None and error is None:
        raise TypeError("target_status or error is required")

    repair_stage = _repair_stage_for(error) if error is not None else None
    await _begin_write(db)
    job = await _load_job_for_update(db, job_id)
    if expected_status is not None and job.status != expected_status:
        raise ConcurrentProductionTransition(
            f"expected job {job.id} in {expected_status}, found {job.status}"
        )

    if target_status is None:
        target_status = _error_target(error)
        for path_status in _path_to_error_status(job.status, target_status):
            await _transition_locked(db, job, path_status)
    else:
        await _transition_locked(
            db,
            job,
            target_status,
            expected_status=expected_status,
        )

    if error is not None:
        job.error_code = error.code.value
        job.error_context = copy.deepcopy(dict(error.context))
        job.publishable = False
    elif target_status == "running":
        job.error_code = None
        job.error_context = None
    if repair_stage is not None:
        job.current_stage = repair_stage
    await db.flush()
    return job


def _artifact_stage(artifact: ArtifactVersion) -> Optional[str]:
    report = artifact.quality_report
    if isinstance(report, dict) and isinstance(report.get("stage"), str):
        return report["stage"]
    return _KIND_TO_STAGE.get(artifact.kind)


async def _job_artifacts(
    db: AsyncSession, job_id: str
) -> List[ArtifactVersion]:
    return list(
        (
            await db.execute(
                select(ArtifactVersion)
                .where(ArtifactVersion.job_id == job_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


def _validated_artifact_ids(
    artifacts: Sequence[ArtifactVersion],
    artifact_ids: Iterable[str],
) -> List[ArtifactVersion]:
    requested_ids = list(dict.fromkeys(artifact_ids))
    by_id = {artifact.id: artifact for artifact in artifacts}
    missing_ids = [
        artifact_id for artifact_id in requested_ids if artifact_id not in by_id
    ]
    if missing_ids:
        raise ValueError(
            "artifact not found for job or belongs to another job: "
            + ", ".join(missing_ids)
        )
    return [by_id[artifact_id] for artifact_id in requested_ids]


def _invalidate_artifact_graph(
    artifacts: Sequence[ArtifactVersion], root_ids: Set[str]
) -> None:
    invalidated_ids = set(root_ids)
    for artifact in artifacts:
        if artifact.id in invalidated_ids:
            artifact.is_stale = True

    changed = True
    while changed:
        changed = False
        for artifact in artifacts:
            if artifact.id in invalidated_ids:
                continue
            if invalidated_ids.intersection(artifact.dependency_ids or []):
                artifact.is_stale = True
                invalidated_ids.add(artifact.id)
                changed = True


async def _move_to_running(db: AsyncSession, job: ProductionJob) -> None:
    if job.status == "running":
        return
    if job.status == "quality_check":
        path = ["retrying", "running"]
    else:
        path = ["running"]
    for target_status in path:
        await _transition_locked(db, job, target_status)


async def claim_stage(
    db: AsyncSession,
    job_id: str,
    stage: str,
    signature: str,
    *,
    changed_dependency_ids: Optional[Sequence[str]] = None,
) -> StageClaim:
    """Reuse accepted stage output or atomically claim a scoped regeneration."""
    await _begin_write(db)
    job = await _load_job_for_update(db, job_id)
    artifacts = await _job_artifacts(db, job_id)
    stage_outputs = [
        artifact for artifact in artifacts if _artifact_stage(artifact) == stage
    ]
    accepted_outputs = [
        artifact for artifact in stage_outputs if artifact.status == "accepted"
    ]
    current_accepted_outputs = [
        artifact for artifact in accepted_outputs if artifact.is_current
    ]

    if (
        job.current_stage == stage
        and job.input_signature == signature
        and job.status == "succeeded"
        and current_accepted_outputs
        and all(not artifact.is_stale for artifact in current_accepted_outputs)
    ):
        return StageClaim(
            action="reuse",
            reason="matching accepted artifacts are current",
        )

    if job.status == "running":
        raise ConcurrentProductionTransition(
            f"production job {job.id} is already running an active stage claim"
        )

    changed_artifacts = _validated_artifact_ids(
        artifacts,
        changed_dependency_ids or [],
    )
    inputs_changed = bool(current_accepted_outputs) and (
        job.current_stage != stage or job.input_signature != signature
    )
    root_ids = {artifact.id for artifact in changed_artifacts}
    if inputs_changed:
        root_ids.update(artifact.id for artifact in current_accepted_outputs)

    await _move_to_running(db, job)
    if root_ids:
        _invalidate_artifact_graph(artifacts, root_ids)
    job.current_stage = stage
    # A caller-provided digest or short opaque token is already canonical for the
    # caller's contract. Claiming never silently re-hashes it.
    job.input_signature = signature
    job.is_stale = True
    job.publishable = False
    job.error_code = None
    job.error_context = None
    await db.flush()
    return StageClaim(
        action="run",
        reason="stage inputs changed" if root_ids else "stage requires execution",
    )


async def complete_stage(
    db: AsyncSession,
    job_id: str,
    stage: str,
    signature: str,
    *,
    artifact_ids: Optional[Sequence[str]] = None,
) -> ProductionJob:
    """Accept current fresh outputs and complete a claimed stage idempotently."""
    await _begin_write(db)
    job = await _load_job_for_update(db, job_id)
    artifacts = await _job_artifacts(db, job_id)

    if artifact_ids is None:
        selected = [
            artifact
            for artifact in artifacts
            if _artifact_stage(artifact) == stage
            and artifact.is_current
            and not artifact.is_stale
        ]
    else:
        selected = _validated_artifact_ids(artifacts, artifact_ids)

    if not selected:
        raise ValueError(f"stage {stage} has no current fresh outputs to accept")
    for artifact in selected:
        if _artifact_stage(artifact) != stage:
            raise ValueError(
                f"artifact {artifact.id} does not belong to stage {stage}"
            )
        if not artifact.is_current or artifact.is_stale:
            raise ValueError(
                f"artifact {artifact.id} is not a current fresh stage output"
            )

    if (
        job.status == "succeeded"
        and job.current_stage == stage
        and job.input_signature == signature
    ):
        if all(artifact.status == "accepted" for artifact in selected):
            return job
        raise ConcurrentProductionTransition(
            f"stage {stage} is already completed with a different output set"
        )

    if job.current_stage != stage or job.input_signature != signature:
        raise ConcurrentProductionTransition(
            f"stage completion no longer matches the active claim for job {job.id}"
        )

    if job.status == "running":
        await _transition_locked(db, job, "quality_check")
    if job.status == "quality_check":
        await _transition_locked(db, job, "succeeded")
    elif job.status != "succeeded":
        raise InvalidProductionTransition(
            f"production job {job.id} cannot complete stage from {job.status}"
        )

    for artifact in selected:
        artifact.status = "accepted"
    job.current_stage = stage
    job.input_signature = signature
    job.is_stale = any(
        artifact.is_current and artifact.is_stale for artifact in artifacts
    )
    job.publishable = False
    job.error_code = None
    job.error_context = None
    await db.flush()
    return job
