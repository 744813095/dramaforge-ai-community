"""Shared final-stage orchestration for publishable media producers."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.quality_production import (
    ArtifactVersion,
    ProductionJob,
    ReviewItemRecord,
)
from ..quality.final_gate import evaluate_final_media
from ..quality.repository import latest_final_report, store_final_report
from .artifacts import ensure_job, register_artifact
from .contracts import CaptionEvidence, FinalMediaReport
from .state import (
    ConcurrentProductionTransition,
    _is_sqlite_lock_error,
    canonical_input_signature,
    claim_stage,
    complete_stage,
    transition_job,
)


_FINAL_CLAIM_TOKEN_KEY = "final_claim_token"
_FINAL_CLAIM_STATE_KEY = "final_claim"
_FINAL_CLAIM_SCHEMA_VERSION = 1
# Final renders may legitimately take hours.  A 24-hour lease avoids stealing
# slow healthy work while still bounding recovery after a crashed worker.
_FINAL_CLAIM_LEASE_SECONDS = 24 * 60 * 60


def _utcnow() -> datetime:
    return datetime.utcnow()


def _claim_timestamp(value: datetime) -> str:
    if value.tzinfo is not None:
        raise ValueError("final claim timestamps must be naive UTC")
    return value.isoformat(timespec="microseconds") + "Z"


def _parse_claim_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("final claim timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value[:-1])
    except ValueError:
        raise ValueError("final claim timestamp is invalid") from None
    if parsed.tzinfo is not None or _claim_timestamp(parsed) != value:
        raise ValueError("final claim timestamp is invalid")
    return parsed


def _new_final_claim_metadata(job: ProductionJob, token: str) -> dict:
    started_at = _utcnow()
    return {
        "schema_version": _FINAL_CLAIM_SCHEMA_VERSION,
        "stage": "final",
        "phase": "claimed",
        "job_id": job.id,
        "owner_id": job.owner_id,
        "domain": job.domain,
        "signature": job.input_signature,
        "token": token,
        "started_at": _claim_timestamp(started_at),
        "lease_seconds": _FINAL_CLAIM_LEASE_SECONDS,
        "lease_expires_at": _claim_timestamp(
            started_at + timedelta(seconds=_FINAL_CLAIM_LEASE_SECONDS)
        ),
    }


def _validated_final_claim_metadata(
    job: ProductionJob, *, require_checkpoint: bool
) -> tuple[dict, datetime]:
    metadata = job.metadata_json
    claim = metadata.get(_FINAL_CLAIM_STATE_KEY) if isinstance(metadata, dict) else None
    if not isinstance(claim, dict):
        raise ValueError("final claim metadata is invalid")
    expected_keys = {
        "schema_version",
        "stage",
        "phase",
        "job_id",
        "owner_id",
        "domain",
        "signature",
        "token",
        "started_at",
        "lease_seconds",
        "lease_expires_at",
    }
    if "checkpoint" in claim:
        expected_keys.add("checkpoint")
    if set(claim) != expected_keys:
        raise ValueError("final claim metadata is invalid")
    token = metadata.get(_FINAL_CLAIM_TOKEN_KEY)
    if (
        type(claim.get("schema_version")) is not int
        or claim["schema_version"] != _FINAL_CLAIM_SCHEMA_VERSION
        or claim.get("stage") != "final"
        or claim.get("phase") not in {"claimed", "checkpointed"}
        or claim.get("job_id") != job.id
        or claim.get("owner_id") != job.owner_id
        or claim.get("domain") != job.domain
        or claim.get("signature") != job.input_signature
        or not isinstance(claim.get("token"), str)
        or not claim["token"]
        or claim["token"] != token
        or type(claim.get("lease_seconds")) is not int
        or claim["lease_seconds"] != _FINAL_CLAIM_LEASE_SECONDS
    ):
        raise ValueError("final claim metadata is invalid")
    started_at = _parse_claim_timestamp(claim.get("started_at"))
    expires_at = _parse_claim_timestamp(claim.get("lease_expires_at"))
    if expires_at != started_at + timedelta(seconds=claim["lease_seconds"]):
        raise ValueError("final claim metadata is invalid")
    checkpoint = claim.get("checkpoint")
    if (
        (claim["phase"] == "claimed" and checkpoint is not None)
        or (claim["phase"] == "checkpointed" and checkpoint is None)
    ):
        raise ValueError("final claim checkpoint phase is invalid")
    if checkpoint is not None:
        if not isinstance(checkpoint, dict) or set(checkpoint) != {
            "artifact_id",
            "path",
            "fingerprint",
        }:
            raise ValueError("final claim checkpoint is invalid")
        if not all(
            isinstance(checkpoint.get(key), str) and checkpoint[key]
            for key in ("artifact_id", "path", "fingerprint")
        ):
            raise ValueError("final claim checkpoint is invalid")
    elif require_checkpoint:
        raise ValueError("final claim checkpoint is invalid")
    return claim, expires_at


def _clear_final_claim_metadata(job: ProductionJob) -> None:
    metadata = dict(job.metadata_json or {})
    metadata.pop(_FINAL_CLAIM_TOKEN_KEY, None)
    metadata.pop(_FINAL_CLAIM_STATE_KEY, None)
    job.metadata_json = metadata or None


def public_final_report_payload(report: Any) -> dict:
    """Serialize report evidence without exposing a host-only manifest path."""
    payload = report.model_dump(mode="json")
    captions = payload.get("captions")
    if isinstance(captions, dict):
        captions["manifest_path"] = None
    return payload


def file_fingerprint(path: Path) -> str:
    path = Path(path)
    try:
        mode = path.lstat().st_mode
    except OSError:
        raise ValueError("media file is missing") from None
    if not stat.S_ISREG(mode):
        raise ValueError("media path is not a regular file")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _job_artifacts(db: AsyncSession, job_id: str) -> list[ArtifactVersion]:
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


def _invalid_artifact_graph_ids(
    root_ids: list[str], artifacts: list[ArtifactVersion]
) -> set[str]:
    """Return every invalid reachable artifact and each affected ancestor."""
    by_id = {artifact.id: artifact for artifact in artifacts}
    invalid: set[str] = set()
    visiting: set[str] = set()
    checked: dict[str, bool] = {}

    def valid(artifact_id: str) -> bool:
        if artifact_id in checked:
            return checked[artifact_id]
        artifact = by_id.get(artifact_id)
        if artifact is None:
            return False
        if artifact_id in visiting:
            invalid.add(artifact_id)
            checked[artifact_id] = False
            return False
        visiting.add(artifact_id)
        own_valid = bool(
            artifact.is_current
            and not artifact.is_stale
            and artifact.media_fingerprint
        )
        if own_valid:
            try:
                own_valid = file_fingerprint(Path(artifact.path)) == artifact.media_fingerprint
            except (OSError, ValueError):
                own_valid = False
        dependencies_valid = True
        for dependency_id in artifact.dependency_ids or []:
            if not isinstance(dependency_id, str) or not valid(dependency_id):
                dependencies_valid = False
        visiting.discard(artifact_id)
        result = bool(own_valid and dependencies_valid)
        checked[artifact_id] = result
        if not result:
            invalid.add(artifact_id)
        return result

    for root_id in root_ids:
        valid(root_id)
    return invalid


async def _invalidate_artifact_evidence(
    db: AsyncSession,
    job: Any,
    root_ids: list[str],
) -> set[str]:
    artifacts = await _job_artifacts(db, job.id)
    invalid_ids = _invalid_artifact_graph_ids(root_ids, artifacts)
    if invalid_ids:
        by_id = {artifact.id: artifact for artifact in artifacts}
        for artifact_id in invalid_ids:
            artifact = by_id.get(artifact_id)
            if artifact is not None:
                artifact.is_stale = True
        job.is_stale = True
        job.publishable = False
        await db.flush()
    return invalid_ids


async def _persist_failed_artifact_evidence(
    db: AsyncSession,
    job: ProductionJob,
    context: dict,
) -> set[str]:
    """Revalidate persisted inputs and stale every failure-affected output."""
    artifacts = await _job_artifacts(db, job.id)
    by_id = {artifact.id: artifact for artifact in artifacts}
    dependency_ids = [
        artifact_id
        for artifact_id in list(context.get("dependency_ids") or [])
        if isinstance(artifact_id, str)
    ]
    final_artifact_id = context.get("generated_final_artifact_id")
    root_ids = list(dependency_ids)
    if isinstance(final_artifact_id, str):
        root_ids.append(final_artifact_id)

    stale_ids = _invalid_artifact_graph_ids(root_ids, artifacts)
    # A generated final is never reusable after its owning invocation failed,
    # even when the external evaluator failed without changing its bytes.
    if isinstance(final_artifact_id, str) and final_artifact_id in by_id:
        stale_ids.add(final_artifact_id)

    # Persist every ancestor affected by a bad input, including intermediate
    # artifacts that were not explicitly listed in the caller context.
    changed = True
    while changed:
        changed = False
        for artifact in artifacts:
            if artifact.id in stale_ids:
                continue
            if stale_ids.intersection(artifact.dependency_ids or []):
                stale_ids.add(artifact.id)
                changed = True

    for artifact_id in stale_ids:
        artifact = by_id.get(artifact_id)
        if artifact is not None:
            artifact.is_stale = True
    job.is_stale = True
    job.publishable = False
    await db.flush()
    return stale_ids


def _materialize_immutable_final(video_path: Path) -> Path:
    """Copy one regular draft to an immutable, content-addressed sibling path."""
    source = Path(video_path)
    digest = file_fingerprint(source)
    source_parent = source.parent.resolve()
    versions_dir = (source_parent / "versions").resolve()
    if versions_dir != source_parent and source_parent not in versions_dir.parents:
        raise ValueError("immutable final path escaped the storage directory")
    versions_dir.mkdir(parents=True, exist_ok=True)
    target = versions_dir / ("%s-%s%s" % (source.stem, digest, source.suffix))
    if target.exists():
        try:
            if file_fingerprint(target) == digest:
                return target
        except ValueError:
            pass
        target = versions_dir / (
            "%s-%s-%s%s" % (source.stem, digest, uuid4().hex, source.suffix)
        )

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".%s-" % source.stem,
        suffix=".tmp",
        dir=str(versions_dir),
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copyfile(source, temporary)
        if file_fingerprint(temporary) != digest:
            raise ValueError("immutable final copy fingerprint mismatch")
        try:
            os.link(str(temporary), str(target))
        except FileExistsError:
            if file_fingerprint(target) != digest:
                target = versions_dir / (
                    "%s-%s-%s%s"
                    % (source.stem, digest, uuid4().hex, source.suffix)
                )
                os.link(str(temporary), str(target))
        return target
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _claim_identity_predicates(context: dict) -> tuple:
    """Return the complete immutable identity for one owned final claim."""
    return (
        ProductionJob.id == context.get("job_id"),
        ProductionJob.is_current.is_(True),
        ProductionJob.owner_id == context.get("owner_id"),
        ProductionJob.domain == context.get("domain"),
        ProductionJob.status.in_(("running", "quality_check")),
        ProductionJob.current_stage == "final",
        ProductionJob.input_signature == context.get("signature"),
        ProductionJob.metadata_json[_FINAL_CLAIM_TOKEN_KEY].as_string()
        == context.get("claim_token"),
    )


def _job_owns_final_claim(job: Any, context: dict) -> bool:
    metadata = dict(job.metadata_json or {}) if job is not None else {}
    owns_claim = bool(
        job is not None
        and job.id == context.get("job_id")
        and job.is_current is True
        and job.owner_id == context.get("owner_id")
        and job.domain == context.get("domain")
        and job.status in {"running", "quality_check"}
        and job.current_stage == "final"
        and job.input_signature == context.get("signature")
        and metadata.get(_FINAL_CLAIM_TOKEN_KEY) == context.get("claim_token")
    )
    if not owns_claim:
        return False
    try:
        claim, _ = _validated_final_claim_metadata(
            job, require_checkpoint=False
        )
    except ValueError:
        return False
    return bool(
        claim["job_id"] == context.get("job_id")
        and claim["owner_id"] == context.get("owner_id")
        and claim["domain"] == context.get("domain")
        and claim["signature"] == context.get("signature")
        and claim["token"] == context.get("claim_token")
    )


def _assert_generated_final_checkpoint(
    job: ProductionJob,
    artifact: Optional[ArtifactVersion],
    context: dict,
    *,
    require_checkpoint: bool,
) -> None:
    try:
        claim, _ = _validated_final_claim_metadata(
            job, require_checkpoint=require_checkpoint
        )
    except ValueError:
        claim = None
    checkpoint = claim.get("checkpoint") if claim is not None else None
    expected_checkpoint = {
        "artifact_id": context.get("generated_final_artifact_id"),
        "path": context.get("generated_final_path"),
        "fingerprint": context.get("generated_final_fingerprint"),
    }
    if (
        not _job_owns_final_claim(job, context)
        or claim is None
        or (
            require_checkpoint
            and (
                claim["phase"] != "checkpointed"
                or checkpoint != expected_checkpoint
            )
        )
        or (not require_checkpoint and claim["phase"] != "claimed")
        or artifact is None
        or artifact.id != context.get("generated_final_artifact_id")
        or artifact.job_id != job.id
        or artifact.kind != "final_video"
        or artifact.path != context.get("generated_final_path")
        or artifact.media_fingerprint
        != context.get("generated_final_fingerprint")
        or artifact.status != "generated"
        or not artifact.is_current
        or artifact.is_stale
    ):
        raise ConcurrentProductionTransition("final stage claim ownership changed")


async def _fresh_generated_final_artifact(
    db: AsyncSession, context: dict
) -> Optional[ArtifactVersion]:
    return await db.scalar(
        select(ArtifactVersion)
        .where(
            ArtifactVersion.id == context.get("generated_final_artifact_id")
        )
        .execution_options(populate_existing=True)
    )


async def _recover_expired_final_claim(
    db: AsyncSession, job: ProductionJob
) -> bool:
    """Recover only an exact expired final checkpoint while holding the job lock."""
    if job.status not in {"running", "quality_check"}:
        return False

    identity_predicates = (
        ProductionJob.id == job.id,
        ProductionJob.is_current.is_(True),
        ProductionJob.owner_id == job.owner_id,
        ProductionJob.domain == job.domain,
        ProductionJob.status.in_(("running", "quality_check")),
        ProductionJob.current_stage == "final",
        ProductionJob.input_signature == job.input_signature,
    )
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        # ensure_job normally starts BEGIN IMMEDIATE.  Callers that entered
        # with an existing deferred transaction still need a real SQLite write
        # lock before inspecting/reclaiming the lease.
        try:
            result = await db.execute(
                text(
                    "UPDATE production_jobs SET publishable = publishable "
                    "WHERE id = :job_id AND is_current = 1 "
                    "AND owner_id = :owner_id AND domain = :domain "
                    "AND status IN ('running', 'quality_check') "
                    "AND current_stage = 'final' AND input_signature = :signature"
                ),
                {
                    "job_id": job.id,
                    "owner_id": job.owner_id,
                    "domain": job.domain,
                    "signature": job.input_signature,
                },
            )
        except OperationalError as exc:
            if _is_sqlite_lock_error(db, exc):
                raise ConcurrentProductionTransition(
                    "production job is locked by an active final claim"
                ) from exc
            raise
        if result.rowcount != 1:
            raise ConcurrentProductionTransition(
                "production job is already running an active stage claim"
            )
    statement = select(ProductionJob).where(*identity_predicates)
    if dialect != "sqlite":
        statement = statement.with_for_update()
    locked_job = await db.scalar(
        statement.execution_options(populate_existing=True)
    )
    if locked_job is None:
        raise ConcurrentProductionTransition(
            "production job changed while checking active final claim"
        )
    if locked_job.status != "running" or locked_job.current_stage != "final":
        raise ConcurrentProductionTransition(
            "production job is already running an active stage claim"
        )
    try:
        claim, expires_at = _validated_final_claim_metadata(
            locked_job, require_checkpoint=False
        )
    except ValueError as exc:
        raise ConcurrentProductionTransition(
            "active final claim metadata requires safe recovery"
        ) from exc
    if _utcnow() <= expires_at:
        raise ConcurrentProductionTransition(
            "production job is already running an active stage claim"
        )
    if claim["phase"] == "checkpointed":
        try:
            claim, _ = _validated_final_claim_metadata(
                locked_job, require_checkpoint=True
            )
        except ValueError as exc:
            raise ConcurrentProductionTransition(
                "expired final claim metadata requires safe recovery"
            ) from exc
        checkpoint_identity = claim["checkpoint"]
        checkpoint = await db.scalar(
            select(ArtifactVersion)
            .where(ArtifactVersion.id == checkpoint_identity["artifact_id"])
            .execution_options(populate_existing=True)
        )
        if (
            checkpoint is None
            or checkpoint.job_id != locked_job.id
            or checkpoint.kind != "final_video"
            or checkpoint.path != checkpoint_identity["path"]
            or checkpoint.media_fingerprint != checkpoint_identity["fingerprint"]
            or checkpoint.status != "generated"
            or not checkpoint.is_current
            or checkpoint.is_stale
        ):
            raise ConcurrentProductionTransition(
                "expired final checkpoint requires safe recovery"
            )
        checkpoint.is_stale = True
    locked_job.is_stale = True
    locked_job.publishable = False
    await transition_job(
        db,
        locked_job.id,
        "failed",
        expected_status="running",
    )
    locked_job.error_code = "compose.interrupted"
    locked_job.error_context = {"stage": "final"}
    _clear_final_claim_metadata(locked_job)
    await db.flush()
    return True


async def _assert_owned_final_claim(db: AsyncSession, context: dict) -> Any:
    if context.get("reuse") or not context.get("owned_claim"):
        raise ConcurrentProductionTransition("final stage claim is not owned")
    job = await db.scalar(
        select(ProductionJob)
        .where(*_claim_identity_predicates(context))
        .execution_options(populate_existing=True)
    )
    if not _job_owns_final_claim(job, context):
        raise ConcurrentProductionTransition("final stage claim ownership changed")
    return job


async def _claim_final_stage_write(db: AsyncSession, context: dict) -> ProductionJob:
    """CAS the live claim and retain its row/write lock through final persistence."""
    if context.get("reuse") or not context.get("owned_claim"):
        raise ConcurrentProductionTransition("final stage claim is not owned")
    result = await db.execute(
        update(ProductionJob)
        .where(*_claim_identity_predicates(context))
        .values(publishable=False)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.expire_all()
        raise ConcurrentProductionTransition("final stage claim ownership changed")
    statement = select(ProductionJob).where(*_claim_identity_predicates(context))
    if db.get_bind().dialect.name != "sqlite":
        statement = statement.with_for_update()
    job = await db.scalar(statement.execution_options(populate_existing=True))
    if not _job_owns_final_claim(job, context):
        raise ConcurrentProductionTransition("final stage claim ownership changed")
    return job


async def _live_review_hold(db: AsyncSession, context: dict) -> bool:
    """Read the current hold while the final-stage job write lock is retained."""
    statement = select(ProductionJob).where(
        ProductionJob.id == context["job_id"]
    )
    if db.get_bind().dialect.name != "sqlite":
        statement = statement.with_for_update()
    job = await db.scalar(statement.execution_options(populate_existing=True))
    if job is None:
        raise ValueError("production job not found")
    pending_review = await db.scalar(
        select(ReviewItemRecord.id)
        .where(
            ReviewItemRecord.job_id == context["job_id"],
            ReviewItemRecord.status == "pending",
        )
        .limit(1)
    )
    return bool(
        context.get("review_hold")
        or job.status == "review_required"
        or pending_review is not None
    )


async def current_artifact(
    db: AsyncSession,
    job_id: str,
    kind: str,
    shot_id: Optional[Any] = None,
) -> Optional[ArtifactVersion]:
    shot_value = str(shot_id) if shot_id is not None else None
    statement = select(ArtifactVersion).where(
        ArtifactVersion.job_id == job_id,
        ArtifactVersion.kind == kind,
        ArtifactVersion.is_current.is_(True),
        ArtifactVersion.is_stale.is_(False),
    )
    if shot_value is None:
        statement = statement.where(ArtifactVersion.shot_id.is_(None))
    else:
        statement = statement.where(ArtifactVersion.shot_id == shot_value)
    return await db.scalar(
        statement.order_by(ArtifactVersion.created_at.desc()).limit(1)
    )


async def register_or_reuse_file(
    db: AsyncSession,
    job_id: str,
    kind: str,
    path: Any,
    *,
    shot_id: Optional[Any] = None,
    dependency_ids: Optional[list] = None,
    stage: str,
    parameters: Optional[dict] = None,
    force_new_version: bool = False,
) -> Optional[ArtifactVersion]:
    media_path = Path(path)
    if not media_path.is_file():
        return None
    fingerprint = file_fingerprint(media_path)
    current = await current_artifact(db, job_id, kind, shot_id)
    if current is not None and not force_new_version:
        current_path_valid = False
        if current.media_fingerprint:
            try:
                current_path_valid = (
                    file_fingerprint(Path(current.path))
                    == current.media_fingerprint
                )
            except (OSError, ValueError):
                current_path_valid = False
        if current_path_valid and current.media_fingerprint == fingerprint:
            return current
        if not current_path_valid:
            current.is_stale = True
    return await register_artifact(
        db,
        job_id,
        kind,
        media_path,
        shot_id=str(shot_id) if shot_id is not None else None,
        dependency_ids=list(dependency_ids or []),
        parameters=dict(parameters or {}),
        quality_report={"stage": stage},
    )


async def prepare_final_stage(
    db: AsyncSession,
    domain: str,
    owner_id: str,
    sources: list[dict],
    *,
    domain_inputs: dict,
    render_parameters: dict,
    policy_version: str,
) -> dict:
    """Register existing dependencies and claim a deterministic final stage."""
    try:
        job = await ensure_job(db, domain, owner_id)
    except OperationalError as exc:
        if _is_sqlite_lock_error(db, exc):
            raise ConcurrentProductionTransition(
                "production job is locked by a concurrent final transition"
            ) from exc
        raise
    # Protect active work before registering caller sources.  An expired claim
    # is recoverable only when its persisted final checkpoint proves exact
    # ownership; corrupt, non-final, or incomplete claims remain untouched.
    await _recover_expired_final_claim(db, job)
    pending_review = await db.scalar(
        select(ReviewItemRecord.id)
        .where(
            ReviewItemRecord.job_id == job.id,
            ReviewItemRecord.status == "pending",
        )
        .limit(1)
    )
    review_hold = job.status == "review_required" or pending_review is not None
    dependencies = []
    for source in sources:
        artifact = await register_or_reuse_file(
            db,
            job.id,
            str(source["kind"]),
            source.get("path"),
            shot_id=source.get("shot_id"),
            stage=str(source.get("stage") or "visuals"),
        )
        if artifact is not None:
            dependencies.append(artifact)

    signature = canonical_input_signature(
        domain_inputs,
        {artifact.id: artifact.media_fingerprint for artifact in dependencies},
        policy_version,
        {},
        render_parameters,
    )
    claim = await claim_stage(db, job.id, "final", signature)
    reusable_artifact = None
    reusable_report = None
    if claim.action == "reuse":
        reusable_artifact = await current_artifact(db, job.id, "final_video")
        invalid_ids = set()
        if reusable_artifact is not None:
            invalid_ids = await _invalidate_artifact_evidence(
                db, job, [reusable_artifact.id]
            )
        try:
            reusable_report = (
                None if invalid_ids else await latest_final_report(db, job.id)
            )
        except ValueError:
            if reusable_artifact is not None:
                reusable_artifact.is_stale = True
            job.is_stale = True
            job.publishable = False
            await db.flush()
            reusable_report = None
        if (
            reusable_artifact is None
            or reusable_report is None
            or reusable_report.artifact_version_id != reusable_artifact.id
        ):
            if reusable_artifact is not None:
                reusable_artifact.is_stale = True
            job.is_stale = True
            job.publishable = False
            await db.flush()
            claim = await claim_stage(db, job.id, "final", signature)
            reusable_artifact = None
            reusable_report = None
    claim_token = None
    owned_claim = claim.action == "run"
    if owned_claim:
        claim_token = uuid4().hex
        metadata = dict(job.metadata_json or {})
        metadata[_FINAL_CLAIM_TOKEN_KEY] = claim_token
        metadata[_FINAL_CLAIM_STATE_KEY] = _new_final_claim_metadata(
            job, claim_token
        )
        job.metadata_json = metadata
        await db.flush()
    await db.commit()
    return {
        "job_id": job.id,
        "domain": domain,
        "owner_id": owner_id,
        "dependency_ids": [artifact.id for artifact in dependencies],
        "signature": signature,
        "reuse": claim.action == "reuse",
        "artifact": reusable_artifact,
        "report": reusable_report,
        "review_hold": review_hold,
        "owned_claim": owned_claim,
        "claim_token": claim_token,
    }


async def finish_final_stage(
    db: AsyncSession,
    context: dict,
    video_path: Path,
    caption_evidence: Any,
    compose_summary: dict,
    domain_scores: Optional[dict] = None,
    *,
    expected_size: Optional[tuple[int, int]] = None,
) -> dict:
    """Register and probe the exact returned MP4, then persist its report."""
    job = await _assert_owned_final_claim(db, context)
    artifacts = await _job_artifacts(db, context["job_id"])
    invalid_dependencies = _invalid_artifact_graph_ids(
        list(context.get("dependency_ids") or []), artifacts
    )
    if invalid_dependencies:
        by_id = {artifact.id: artifact for artifact in artifacts}
        for artifact_id in invalid_dependencies:
            artifact = by_id.get(artifact_id)
            if artifact is not None:
                artifact.is_stale = True
        job.is_stale = True
        job.publishable = False
        await db.flush()
        raise ValueError("final stage dependency evidence is invalid")

    immutable_video_path = _materialize_immutable_final(Path(video_path))
    artifact = await register_or_reuse_file(
        db,
        context["job_id"],
        "final_video",
        immutable_video_path,
        dependency_ids=context["dependency_ids"],
        stage="final",
        parameters={"compose": compose_summary},
        force_new_version=True,
    )
    if artifact is None:
        raise ValueError("final publish video is missing")
    if artifact.job_id != job.id:
        raise ValueError("final artifact does not belong to the owned job")

    # Persist the immutable final in a deliberately nonpublishable/generated
    # state before entering an external evaluator.  Real callers roll back or
    # close their original Session on evaluator failure, so this checkpoint is
    # what allows a fresh failure transaction to retain forensic evidence.
    context["generated_final_artifact_id"] = artifact.id
    context["generated_final_path"] = artifact.path
    context["generated_final_fingerprint"] = artifact.media_fingerprint
    checkpoint_job = await _claim_final_stage_write(db, context)
    _assert_generated_final_checkpoint(
        checkpoint_job, artifact, context, require_checkpoint=False
    )
    metadata = dict(checkpoint_job.metadata_json or {})
    claim_metadata = dict(metadata[_FINAL_CLAIM_STATE_KEY])
    claim_metadata["phase"] = "checkpointed"
    claim_metadata["checkpoint"] = {
        "artifact_id": artifact.id,
        "path": artifact.path,
        "fingerprint": artifact.media_fingerprint,
    }
    metadata[_FINAL_CLAIM_STATE_KEY] = claim_metadata
    checkpoint_job.metadata_json = metadata
    await db.flush()
    await db.commit()

    # Reacquire the exact claim after the checkpoint and retain its row/write
    # lock while probing, so a takeover cannot cross the finish-time gate.
    locked_job = await _claim_final_stage_write(db, context)
    artifact = await _fresh_generated_final_artifact(db, context)
    _assert_generated_final_checkpoint(
        locked_job, artifact, context, require_checkpoint=True
    )

    report = await evaluate_final_media(
        locked_job.id,
        artifact.id,
        locked_job.domain,
        immutable_video_path,
        CaptionEvidence.model_validate(caption_evidence),
        domain_scores
        or {"visual": 100, "domain": 100, "rhythm": 100, "completeness": 100},
        stale=bool(artifact.is_stale),
        **({"expected_size": expected_size} if expected_size is not None else {}),
    )
    # Evaluators are external/fallible. Revalidate their return before the
    # success transition, then CAS the exact claim and bytes a second time.
    if not isinstance(report, FinalMediaReport):
        report = FinalMediaReport.model_validate(report)
    report = FinalMediaReport.model_validate(report.model_dump(mode="json"))
    job = await _claim_final_stage_write(db, context)
    artifact = await _fresh_generated_final_artifact(db, context)
    _assert_generated_final_checkpoint(
        job, artifact, context, require_checkpoint=True
    )
    if (
        not _job_owns_final_claim(job, context)
        or report.job_id != job.id
        or report.artifact_version_id != artifact.id
        or report.domain.value != job.domain
        or job.owner_id != context.get("owner_id")
        or artifact.id != context.get("generated_final_artifact_id")
        or artifact.job_id != job.id
        or artifact.status != "generated"
    ):
        raise ValueError("final media report provenance is invalid")
    invalid_evidence = await _invalidate_artifact_evidence(
        db, job, [artifact.id]
    )
    if invalid_evidence:
        raise ValueError("final stage evidence is invalid after evaluation")

    # This is the last fallible validation before the success transition.  The
    # write/row lock claimed above is retained until store_final_report commits,
    # so a concurrent review enqueue cannot cross this decision boundary.
    effective_review_hold = await _live_review_hold(db, context)
    completed_job = await complete_stage(
        db,
        context["job_id"],
        "final",
        context["signature"],
        artifact_ids=[artifact.id],
    )
    _clear_final_claim_metadata(completed_job)
    await db.flush()
    # Completion and the report/job publish flags are committed atomically by
    # store_final_report below; do not add fallible reads after completion.
    persisted = await store_final_report(
        db,
        report,
        job_publishable_override=False if effective_review_hold else None,
    )
    effective_publishable = bool(
        persisted.publishable and not effective_review_hold
    )
    public_report = persisted.model_copy(
        deep=True, update={"publishable": effective_publishable}
    )
    return {
        "video_path": immutable_video_path,
        "production_job_id": context["job_id"],
        "final_media_report": public_final_report_payload(public_report),
        "delivery_score": persisted.delivery_score,
        "publishable": effective_publishable,
    }


async def fail_final_stage(
    db: AsyncSession,
    context: Optional[dict],
    *,
    error_code: str = "compose.failed",
) -> bool:
    """Fail only the exact final-stage claim owned by this invocation."""
    if not context or not context.get("owned_claim") or context.get("reuse"):
        return False
    try:
        job = await _claim_final_stage_write(db, context)
        expected_status = job.status
        await _persist_failed_artifact_evidence(db, job, context)
        await transition_job(
            db,
            context["job_id"],
            "failed",
            expected_status=expected_status,
        )
        job.publishable = False
        job.error_code = str(error_code or "compose.failed")
        job.error_context = {"stage": "final"}
        _clear_final_claim_metadata(job)
        await db.commit()
        return True
    except ConcurrentProductionTransition:
        await db.rollback()
        return False


async def attach_stage_dependencies(
    db: AsyncSession,
    context: dict,
    sources: list[dict],
) -> list[str]:
    """Register generated stage outputs before the final artifact references them."""
    dependency_ids = list(context.get("dependency_ids") or [])
    for source in sources:
        artifact = await register_or_reuse_file(
            db,
            context["job_id"],
            str(source["kind"]),
            source.get("path"),
            shot_id=source.get("shot_id"),
            stage=str(source.get("stage") or "visuals"),
        )
        if artifact is not None and artifact.id not in dependency_ids:
            dependency_ids.append(artifact.id)
    context["dependency_ids"] = dependency_ids
    await db.commit()
    return dependency_ids


def reused_publish_fields(context: dict) -> dict:
    report = context.get("report")
    artifact = context.get("artifact")
    if report is None or artifact is None:
        raise ValueError("reused publish result lacks current evidence")
    return {
        "video_path": Path(artifact.path),
        "production_job_id": context["job_id"],
        "final_media_report": public_final_report_payload(report),
        "delivery_score": report.delivery_score,
        "publishable": report.publishable,
    }


__all__ = [
    "attach_stage_dependencies",
    "current_artifact",
    "file_fingerprint",
    "fail_final_stage",
    "finish_final_stage",
    "prepare_final_stage",
    "public_final_report_payload",
    "register_or_reuse_file",
    "reused_publish_fields",
]
