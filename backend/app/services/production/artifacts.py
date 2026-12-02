"""Registry operations for shared production jobs and artifact versions."""

import hashlib
from pathlib import Path
from typing import Optional, Union

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.quality_production import ArtifactVersion, ProductionJob


def _dialect_name(db: AsyncSession) -> str:
    return db.get_bind().dialect.name


async def _begin_sqlite_write(db: AsyncSession) -> None:
    if _dialect_name(db) == "sqlite" and not db.in_transaction():
        await db.execute(text("BEGIN IMMEDIATE"))


async def _find_current_job(
    db: AsyncSession, domain: str, owner_id: str
) -> Optional[ProductionJob]:
    return await db.scalar(
        select(ProductionJob)
        .where(
            ProductionJob.domain == domain,
            ProductionJob.owner_id == owner_id,
            ProductionJob.is_current.is_(True),
        )
        .order_by(ProductionJob.created_at.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


async def ensure_job(
    db: AsyncSession, domain: str, owner_id: str
) -> ProductionJob:
    """Return the current job for an owner, creating it only when absent."""
    domain_value = getattr(domain, "value", domain)
    await _begin_sqlite_write(db)
    existing = await _find_current_job(db, domain_value, owner_id)
    if existing is not None:
        return existing

    job = ProductionJob(domain=domain_value, owner_id=owner_id)
    try:
        async with db.begin_nested():
            db.add(job)
            await db.flush()
    except IntegrityError as exc:
        db.expire_all()
        existing = await _find_current_job(db, domain_value, owner_id)
        if existing is None:
            raise RuntimeError(
                "current production job changed concurrently; retry ensure_job"
            ) from exc
        return existing
    return job


def _fingerprint(path: Path) -> Optional[str]:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as media_file:
        for chunk in iter(lambda: media_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def _validate_artifact_references(
    db: AsyncSession,
    job_id: str,
    parent_version_id: Optional[str],
    dependency_ids: Optional[list],
    *,
    lock_job: bool,
) -> ProductionJob:
    job_statement = select(ProductionJob).where(ProductionJob.id == job_id)
    if lock_job and _dialect_name(db) != "sqlite":
        job_statement = job_statement.with_for_update()
    job = await db.scalar(job_statement.execution_options(populate_existing=True))
    if job is None:
        raise ValueError(f"production job not found: {job_id}")

    references = []
    if parent_version_id is not None:
        references.append(("parent", parent_version_id))
    references.extend(("dependency", item) for item in dependency_ids or [])
    if not references:
        return job

    reference_ids = {item for _, item in references}
    found = {
        artifact.id: artifact
        for artifact in (
            (
                await db.execute(
                    select(ArtifactVersion).where(
                        ArtifactVersion.id.in_(reference_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
    }
    for reference_kind, reference_id in references:
        reference = found.get(reference_id)
        if reference is None:
            raise ValueError(f"{reference_kind} artifact not found: {reference_id}")
        if reference.job_id != job_id:
            raise ValueError(
                f"{reference_kind} artifact belongs to another job: {reference_id}"
            )
    return job


async def register_artifact(
    db: AsyncSession,
    job_id: str,
    kind: str,
    path: Union[str, Path],
    *,
    shot_id: Optional[str] = None,
    parent_version_id: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    model_version: Optional[str] = None,
    prompt: Optional[str] = None,
    negative_prompt: Optional[str] = None,
    parameters: Optional[dict] = None,
    reference_assets: Optional[list] = None,
    dependency_ids: Optional[list] = None,
    estimated_cost: Optional[float] = None,
    actual_cost: Optional[float] = None,
    retry_reason: Optional[str] = None,
    quality_report: Optional[dict] = None,
    status: str = "generated",
    make_current: bool = True,
) -> ArtifactVersion:
    """Record an immutable artifact version and optionally make it current."""
    if make_current:
        await _begin_sqlite_write(db)
    await _validate_artifact_references(
        db,
        job_id,
        parent_version_id,
        dependency_ids,
        lock_job=make_current,
    )
    local_path = Path(path)
    artifact = ArtifactVersion(
        job_id=job_id,
        shot_id=shot_id,
        kind=kind,
        parent_version_id=parent_version_id,
        provider=provider,
        model=model,
        model_version=model_version,
        prompt=prompt,
        negative_prompt=negative_prompt,
        parameters=parameters,
        reference_assets=reference_assets,
        dependency_ids=dependency_ids,
        path=str(local_path),
        media_fingerprint=_fingerprint(local_path),
        estimated_cost=estimated_cost,
        actual_cost=actual_cost,
        retry_reason=retry_reason,
        quality_report=quality_report,
        is_current=False,
        is_stale=False,
        status=status,
    )
    db.add(artifact)
    await db.flush()
    if make_current:
        await adopt_artifact(db, artifact.id)
    return artifact


async def invalidate_dependents(db: AsyncSession, replaced_id: str) -> None:
    """Recursively mark artifacts depending on a replaced version as stale."""
    replaced = await db.get(ArtifactVersion, replaced_id)
    if replaced is None:
        raise ValueError(f"artifact not found: {replaced_id}")

    artifacts = list(
        (
            await db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == replaced.job_id
                )
            )
        )
        .scalars()
        .all()
    )
    invalidated_ids = {replaced_id}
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
    await db.flush()


async def adopt_artifact(db: AsyncSession, artifact_id: str) -> ArtifactVersion:
    """Adopt a candidate and invalidate products of matching old versions."""
    await _begin_sqlite_write(db)
    artifact = await db.scalar(
        select(ArtifactVersion)
        .where(ArtifactVersion.id == artifact_id)
        .execution_options(populate_existing=True)
    )
    if artifact is None:
        raise ValueError(f"artifact not found: {artifact_id}")

    job_statement = select(ProductionJob).where(ProductionJob.id == artifact.job_id)
    if _dialect_name(db) != "sqlite":
        job_statement = job_statement.with_for_update()
    job = await db.scalar(job_statement.execution_options(populate_existing=True))
    if job is None:
        raise ValueError(f"production job not found: {artifact.job_id}")

    artifacts = list(
        (
            await db.execute(
                select(ArtifactVersion)
                .where(ArtifactVersion.job_id == artifact.job_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    previous_versions = [
        previous
        for previous in artifacts
        if previous.id != artifact.id
        and previous.kind == artifact.kind
        and previous.shot_id == artifact.shot_id
        and previous.is_current
    ]
    for previous in previous_versions:
        previous.is_current = False
        await invalidate_dependents(db, previous.id)
    if previous_versions:
        await db.flush()

    artifact.is_current = True
    artifact.is_stale = False
    if previous_versions:
        job.is_stale = True
        job.publishable = False
    await db.flush()
    return artifact
