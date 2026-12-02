"""Persistence and state transitions for the shared exception review queue."""

from __future__ import annotations

import copy
import math
import ntpath
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import STORAGE_DIR
from ...models.quality_production import (
    ArtifactVersion,
    ProductionJob,
    QualityFindingRecord,
    ReviewItemRecord,
)
from ...models.task import AIConfig
from .artifacts import adopt_artifact


REVIEW_STATUSES = frozenset(
    {"pending", "accepted", "regenerate_requested", "abandoned"}
)
REVIEW_DOMAINS = frozenset({"comic", "knowledge_video"})
REGENERATION_ACTIONS = frozenset({"regenerate", "edit_prompt", "switch_model"})
REVIEW_ACTIONS = frozenset({"accept", *REGENERATION_ACTIONS, "abandon"})

_RESUME_POINTS = frozenset(
    {
        "facts",
        "images",
        "visuals",
        "clips",
        "audio",
        "captions",
        "compose",
        "final",
        "quality_check",
    }
)
_SAFE_REASON = re.compile(r"^[a-zA-Z0-9_.:-]{1,200}$")
_SENSITIVE_KEY_MARKERS = (
    "access_key",
    "api_key",
    "apikey",
    "auth",
    "authorization",
    "bearer",
    "client_secret",
    "cookie",
    "credential",
    "password",
    "private_key",
    "raw_exception",
    "raw_response",
    "secret",
    "session",
    "token",
)
_SENSITIVE_QUERY_MARKERS = (
    "access_key",
    "api_key",
    "apikey",
    "auth",
    "credential",
    "password",
    "secret",
    "signature",
    "token",
)
_SENSITIVE_QUERY_NAMES = frozenset(
    {
        "awsaccesskeyid",
        "expires",
        "googleaccessid",
        "key_pair_id",
        "policy",
        "se",
        "sig",
        "signature",
        "skoid",
        "sks",
        "skt",
        "sktid",
        "skv",
        "sp",
        "spr",
        "sv",
    }
)
_SECRET_VALUE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._~+/=-]{8,}|"
    r"(?:authorization|api[_-]?key|access[_-]?key|token|secret|password|credential)"
    r"\s*[:=]\s*\S+|sk-[a-z0-9_-]{12,})"
)
_MALFORMED_PERCENT_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_URL_SCHEME_PREFIX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_MAX_CANONICAL_TEXT_LENGTH = 16384
_MAX_UNQUOTE_ROUNDS = 8
_OMIT = object()


@dataclass(frozen=True)
class _CanonicalUnquoteResult:
    candidates: Tuple[str, ...]
    stable: bool


class ReviewNotFoundError(ValueError):
    """The requested review item does not exist."""


class ReviewValidationError(ValueError):
    """The request or persisted review provenance is invalid."""


class ReviewActionValidationError(ValueError):
    """A well-formed client action is invalid for the selected review."""


class ReviewConflictError(RuntimeError):
    """The review has already been resolved with a different action."""


def _dialect_name(db: AsyncSession) -> str:
    return db.get_bind().dialect.name


async def _begin_write(db: AsyncSession) -> None:
    if _dialect_name(db) == "sqlite" and not db.in_transaction():
        await db.execute(text("BEGIN IMMEDIATE"))


def _normalise_ids(values: Sequence[str], label: str) -> List[str]:
    if isinstance(values, (str, bytes)) or not isinstance(
        values, (list, tuple, set, frozenset)
    ):
        raise ReviewValidationError(f"{label} must be a collection of ids")
    normalised: List[str] = []
    for raw_value in values:
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise ReviewValidationError(f"{label} contains an invalid id")
        value = raw_value.strip()
        if len(value) > 100:
            raise ReviewValidationError(f"{label} contains an invalid id")
        if value not in normalised:
            normalised.append(value)
    return normalised


def _validate_persisted_ids(values: Any, label: str) -> List[str]:
    if type(values) is not list:
        raise ReviewValidationError(f"stored {label} is not a canonical array")
    normalised = _normalise_ids(values, label)
    if values != normalised:
        raise ReviewValidationError(f"stored {label} is not canonical")
    return normalised


def _normalise_failure_reason(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _SAFE_REASON.fullmatch(value):
        return None
    return value


def _is_security_boundary_character(value: str) -> bool:
    """Identify whitespace/control/format padding without rewriting public text."""
    return value.isspace() or unicodedata.category(value) in {"Cc", "Cf"}


def _security_views(value: str) -> Tuple[str, ...]:
    """Return bounded classification views without rewriting public text.

    Invisible boundary and internal separators can disguise both joined names
    (``s\x01ecret``) and separator-delimited names (``api key``).  Keep the
    original plus removal and underscore-normalized views, deduplicated in
    insertion order; callers use them only for security classification.
    """
    views = [value]
    without_invisible = "".join(
        character
        for character in value
        if not _is_security_boundary_character(character)
    )
    separator_characters: List[str] = []
    pending_separator = False
    for character in value:
        if _is_security_boundary_character(character):
            pending_separator = bool(separator_characters)
            continue
        if pending_separator:
            separator_characters.append("_")
            pending_separator = False
        separator_characters.append(character)
    separator_normalized = "".join(separator_characters)
    for candidate in (without_invisible, separator_normalized):
        if candidate not in views:
            views.append(candidate)
    return tuple(views)


def _matches_sensitive_key(value: str) -> bool:
    normalised = value.lower().replace("-", "_")
    contains_secret_marker = any(
        marker in normalised for marker in _SENSITIVE_KEY_MARKERS
    )
    contains_raw_prompt = normalised == "prompt" or normalised.endswith("_prompt")
    contains_private_references = normalised == "reference_assets"
    return contains_secret_marker or contains_raw_prompt or contains_private_references


def _is_sensitive_key(key: Any) -> bool:
    return any(
        _matches_sensitive_key(security_view)
        for security_view in _security_views(str(key))
    )


def _is_location_key(key: Any) -> bool:
    for security_view in _security_views(str(key)):
        normalised = security_view.lower()
        if normalised in {"file", "path", "url", "uri"} or normalised.endswith(
            ("_file", "_path", "_url", "_uri")
        ):
            return True
    return False


def _canonical_unquote(value: str) -> _CanonicalUnquoteResult:
    """Return bounded decode candidates and whether a fixed point was reached.

    Inputs over 16 KiB are uncertain.  Eight transformations cover ordinary
    nested provider metadata; the ninth call is only a stability probe, and a
    value still changing then is uncertain.
    """
    candidates = [value]
    if len(value) > _MAX_CANONICAL_TEXT_LENGTH:
        return _CanonicalUnquoteResult(tuple(candidates), False)
    for round_index in range(_MAX_UNQUOTE_ROUNDS + 1):
        current = candidates[-1]
        if _MALFORMED_PERCENT_ESCAPE.search(current):
            return _CanonicalUnquoteResult(tuple(candidates), False)
        try:
            next_value = unquote(current, encoding="utf-8", errors="strict")
        except (UnicodeDecodeError, ValueError):
            return _CanonicalUnquoteResult(tuple(candidates), False)
        if next_value == current:
            return _CanonicalUnquoteResult(tuple(candidates), True)
        if round_index == _MAX_UNQUOTE_ROUNDS:
            return _CanonicalUnquoteResult(tuple(candidates), False)
        candidates.append(next_value)
    return _CanonicalUnquoteResult(tuple(candidates), False)


def _candidate_contains_secret_value(value: str) -> bool:
    return any(bool(_SECRET_VALUE.search(view)) for view in _security_views(value))


def _contains_secret_value(value: str) -> bool:
    analysis = _canonical_unquote(value)
    return not analysis.stable or any(
        _candidate_contains_secret_value(candidate)
        for candidate in analysis.candidates
    )


def _sensitive_query_name(value: str) -> bool:
    analysis = _canonical_unquote(value)
    if not analysis.stable:
        return True
    for candidate in analysis.candidates:
        for security_view in _security_views(candidate):
            normalised = security_view.lower().replace("-", "_")
            if (
                normalised in _SENSITIVE_QUERY_NAMES
                or normalised.startswith(("x_amz_", "x_goog_"))
                or any(marker in normalised for marker in _SENSITIVE_QUERY_MARKERS)
            ):
                return True
    return False


def _contains_sensitive_url_metadata(parsed) -> bool:
    for component in (parsed.query, parsed.fragment):
        analysis = _canonical_unquote(component)
        if not analysis.stable:
            return True
        for candidate in analysis.candidates:
            for security_view in _security_views(candidate):
                if _candidate_contains_secret_value(security_view):
                    return True
                try:
                    pairs = parse_qsl(
                        security_view,
                        keep_blank_values=True,
                        encoding="utf-8",
                        errors="strict",
                        max_num_fields=256,
                    )
                except (UnicodeDecodeError, ValueError):
                    return True
                for raw_key, raw_value in pairs:
                    if _sensitive_query_name(raw_key) or _contains_secret_value(
                        raw_value
                    ):
                        return True
    return False


def _canonical_storage_url(value: str) -> Optional[str]:
    if not value.startswith("/storage/"):
        return None
    if "?" in value or "#" in value or "\\" in value or "%" in value:
        return None
    relative = value.removeprefix("/storage/")
    path = PurePosixPath(relative)
    parts = path.parts
    if (
        not relative
        or relative.startswith("/")
        or path.as_posix() != relative
        or any(part in {"", ".", ".."} for part in parts)
    ):
        return None
    return "/storage/" + path.as_posix()


def _safe_storage_url(value: str) -> Optional[str]:
    if value.startswith("/storage/"):
        return _canonical_storage_url(value)
    try:
        configured_storage_root = Path(STORAGE_DIR)
        resolved_storage_root = configured_storage_root.resolve()
        storage_prefixes = {
            f"{root}{os.sep}"
            for root in (configured_storage_root, resolved_storage_root)
            if not str(root).endswith(os.sep)
        }
        storage_prefixes.update(
            str(root)
            for root in (configured_storage_root, resolved_storage_root)
            if str(root).endswith(os.sep)
        )
        matching_prefixes = [
            prefix for prefix in storage_prefixes if value.startswith(prefix)
        ]
        if not matching_prefixes:
            return None
        storage_prefix = max(matching_prefixes, key=len)
        lexical_relative = value.removeprefix(storage_prefix).replace(os.sep, "/")
        if _canonical_storage_url(f"/storage/{lexical_relative}") is None:
            return None
        candidate = Path(value)
        if not candidate.is_absolute():
            return None
        relative = candidate.resolve().relative_to(resolved_storage_root)
    except (OSError, ValueError):
        return None
    return _canonical_storage_url(f"/storage/{relative.as_posix()}")


def _is_host_path(value: str) -> bool:
    return Path(value).is_absolute() or ntpath.isabs(value)


def _public_string(value: str, *, location_only: bool) -> Any:
    """Classify derived views, but only transform an original raw location."""
    analysis = _canonical_unquote(value)
    if not analysis.stable:
        return "[redacted]"
    if any(
        _candidate_contains_secret_value(candidate)
        for candidate in analysis.candidates
    ):
        return "[redacted]"

    # Output conversion is deliberately raw-only.  Decoded or invisible-stripped
    # views below exist solely to classify content and must never replace it.
    raw_storage_url = _safe_storage_url(value)
    has_raw_public_url = False
    for candidate in analysis.candidates:
        for security_view in _security_views(candidate):
            is_raw_view = candidate == value and security_view == value
            storage_url = _safe_storage_url(security_view)
            if storage_url is not None:
                if security_view.startswith("/storage/"):
                    continue
                if not is_raw_view:
                    return _OMIT
                continue
            if _is_host_path(security_view):
                return _OMIT
            if not _URL_SCHEME_PREFIX.match(security_view):
                continue
            try:
                parsed = urlsplit(security_view)
            except ValueError:
                return "[redacted]"
            if parsed.scheme in {"http", "https"}:
                if parsed.username or parsed.password:
                    return "[redacted]"
                if _contains_sensitive_url_metadata(parsed):
                    return "[redacted]"
                if is_raw_view:
                    has_raw_public_url = True
            elif parsed.scheme:
                if parsed.username or parsed.password:
                    return "[redacted]"
                return _OMIT

    if raw_storage_url is not None:
        return raw_storage_url
    if location_only and not has_raw_public_url:
        return _OMIT
    return value


def _public_location(value: str) -> Any:
    return _public_string(value, location_only=True)


def _public_unlabelled_string(value: str) -> Any:
    """Sanitize locations even when persisted JSON gives them opaque keys."""
    return _public_string(value, location_only=False)


def _public_mapping_key(raw_key: Any) -> Optional[str]:
    """Return a key only when emitting it cannot disclose private metadata."""
    item_key = str(raw_key)
    analysis = _canonical_unquote(item_key)
    if not analysis.stable:
        return None
    for candidate in analysis.candidates:
        for security_view in _security_views(candidate):
            if (
                candidate != item_key or security_view != item_key
            ) and _matches_sensitive_key(security_view):
                return None
    if any(
        _candidate_contains_secret_value(candidate)
        for candidate in analysis.candidates
    ):
        return None
    cleaned = _public_string(item_key, location_only=False)
    if cleaned is _OMIT or cleaned != item_key:
        return None
    return item_key


def _canonical_sensitive_key(key: Any) -> Optional[bool]:
    analysis = _canonical_unquote(str(key))
    if not analysis.stable:
        return None
    return any(_is_sensitive_key(candidate) for candidate in analysis.candidates)


def _canonical_location_key(key: Any) -> Optional[bool]:
    analysis = _canonical_unquote(str(key))
    if not analysis.stable:
        return None
    return any(_is_location_key(candidate) for candidate in analysis.candidates)


def public_payload(value: Any, *, key: Optional[str] = None) -> Any:
    """Recursively remove credentials, host paths, and signed locations."""
    if key is not None:
        sensitive_key = _canonical_sensitive_key(key)
        if sensitive_key is not False:
            return "[redacted]"
    if isinstance(value, Mapping):
        output: Dict[str, Any] = {}
        for raw_key, item in value.items():
            item_key = _public_mapping_key(raw_key)
            if item_key is None:
                continue
            cleaned = public_payload(item, key=item_key)
            if cleaned is not _OMIT:
                output[item_key] = cleaned
        return output
    if isinstance(value, (list, tuple)):
        output_items = [public_payload(item) for item in value]
        return [item for item in output_items if item is not _OMIT]
    if isinstance(value, str):
        if _contains_secret_value(value):
            return "[redacted]"
        if key is not None and _canonical_location_key(key):
            return _public_location(value)
        return _public_unlabelled_string(value)
    return value


async def _load_job(db: AsyncSession, job_id: str) -> ProductionJob:
    statement = select(ProductionJob).where(ProductionJob.id == job_id)
    if _dialect_name(db) != "sqlite":
        statement = statement.with_for_update()
    job = await db.scalar(statement.execution_options(populate_existing=True))
    if job is None:
        raise ReviewValidationError("production job not found")
    if job.domain not in REVIEW_DOMAINS:
        raise ReviewValidationError("production job has an unsupported domain")
    return job


async def _load_artifacts(
    db: AsyncSession, artifact_ids: Iterable[str]
) -> Dict[str, ArtifactVersion]:
    ids = list(dict.fromkeys(artifact_ids))
    if not ids:
        return {}
    artifacts = (
        (await db.execute(select(ArtifactVersion).where(ArtifactVersion.id.in_(ids))))
        .scalars()
        .all()
    )
    return {artifact.id: artifact for artifact in artifacts}


async def _load_findings(
    db: AsyncSession, finding_ids: Iterable[str]
) -> Dict[str, QualityFindingRecord]:
    ids = list(dict.fromkeys(finding_ids))
    if not ids:
        return {}
    findings = (
        (
            await db.execute(
                select(QualityFindingRecord).where(QualityFindingRecord.id.in_(ids))
            )
        )
        .scalars()
        .all()
    )
    return {finding.id: finding for finding in findings}


def _validate_artifact_provenance(
    job: ProductionJob,
    shot_id: Optional[str],
    current: Optional[ArtifactVersion],
    candidates: Sequence[ArtifactVersion],
    *,
    require_current: bool,
) -> None:
    if current is None:
        raise ReviewValidationError("current artifact not found")
    if current.job_id != job.id:
        raise ReviewValidationError("current artifact belongs to another job")
    if require_current and (not current.is_current or current.is_stale):
        raise ReviewValidationError("current artifact is not current and fresh")
    if current.shot_id != shot_id:
        raise ReviewValidationError("current artifact does not match review shot")

    for candidate in candidates:
        if candidate.job_id != job.id:
            raise ReviewValidationError("candidate artifact belongs to another job")
        if candidate.id == current.id:
            raise ReviewValidationError("candidate artifact duplicates current artifact")
        if candidate.kind != current.kind or candidate.shot_id != current.shot_id:
            raise ReviewValidationError("candidate artifact does not match review slot")


def _is_ambiguous_finding(finding: QualityFindingRecord) -> bool:
    code = (finding.code or "").lower()
    payload = finding.payload if isinstance(finding.payload, Mapping) else {}
    return (
        any(marker in code for marker in ("ambiguous", "candidate_tie", "close_score"))
        or str(payload.get("suggested_action", "")).strip().lower() == "review"
        or bool(payload.get("ambiguous"))
    )


def _is_blocking_finding(finding: QualityFindingRecord) -> bool:
    return bool(finding.blocks_publish) or (finding.severity or "").lower() == "blocking"


def _validate_finding_provenance(
    job: ProductionJob,
    shot_id: Optional[str],
    findings: Sequence[QualityFindingRecord],
    allowed_artifact_ids: Sequence[str],
    *,
    require_exception: bool,
) -> None:
    if not findings:
        raise ReviewValidationError("review requires at least one finding")
    allowed_ids = set(allowed_artifact_ids)
    for finding in findings:
        if finding.job_id != job.id:
            raise ReviewValidationError("finding belongs to another job")
        if finding.artifact_version_id not in allowed_ids:
            raise ReviewValidationError("finding does not belong to a reviewed artifact")
        if finding.shot_id != shot_id:
            raise ReviewValidationError("finding does not match review shot")
    if require_exception and not any(
        _is_blocking_finding(finding) or _is_ambiguous_finding(finding)
        for finding in findings
    ):
        raise ReviewValidationError("review queue accepts only blocking or ambiguous findings")


async def _review_evidence(
    db: AsyncSession,
    review: ReviewItemRecord,
    *,
    require_current: bool,
) -> Tuple[ProductionJob, ArtifactVersion, List[ArtifactVersion], List[QualityFindingRecord]]:
    candidate_ids = _normalise_ids(review.candidate_artifact_ids or [], "candidate_artifact_ids")
    finding_ids = _normalise_ids(review.finding_ids or [], "finding_ids")
    if not isinstance(review.current_artifact_id, str) or not review.current_artifact_id:
        raise ReviewValidationError("current artifact id is invalid")
    job = await _load_job(db, review.job_id)
    artifacts = await _load_artifacts(
        db, [review.current_artifact_id, *candidate_ids]
    )
    if len(artifacts) != 1 + len(candidate_ids):
        raise ReviewValidationError("review references a missing artifact")
    current = artifacts.get(review.current_artifact_id)
    candidates = [artifacts[candidate_id] for candidate_id in candidate_ids]
    _validate_artifact_provenance(
        job, review.shot_id, current, candidates, require_current=require_current
    )
    findings_by_id = await _load_findings(db, finding_ids)
    if len(findings_by_id) != len(finding_ids):
        raise ReviewValidationError("review references a missing finding")
    findings = [findings_by_id[finding_id] for finding_id in finding_ids]
    _validate_finding_provenance(
        job,
        review.shot_id,
        findings,
        [review.current_artifact_id, *candidate_ids],
        require_exception=False,
    )
    assert current is not None
    return job, current, candidates, findings


async def enqueue_review(
    db: AsyncSession,
    *,
    job_id: str,
    current_artifact_id: str,
    candidate_artifact_ids: Sequence[str],
    finding_ids: Sequence[str],
    resume_from: str,
    shot_id: Optional[str] = None,
    retry_count: int = 0,
    accumulated_cost: float = 0.0,
    last_failure_reason: Optional[str] = None,
) -> ReviewItemRecord:
    """Validate and enqueue one blocking or ambiguous production exception."""
    if not isinstance(job_id, str) or not job_id.strip():
        raise ReviewValidationError("job id is invalid")
    if not isinstance(current_artifact_id, str) or not current_artifact_id.strip():
        raise ReviewValidationError("current artifact id is invalid")
    if resume_from not in _RESUME_POINTS:
        raise ReviewValidationError("resume point is invalid")
    if not isinstance(retry_count, int) or isinstance(retry_count, bool) or retry_count < 0:
        raise ReviewValidationError("retry count is invalid")
    if (
        isinstance(accumulated_cost, bool)
        or not isinstance(accumulated_cost, (int, float))
        or not math.isfinite(float(accumulated_cost))
        or accumulated_cost < 0
    ):
        raise ReviewValidationError("accumulated cost is invalid")

    candidate_ids = _normalise_ids(candidate_artifact_ids, "candidate_artifact_ids")
    finding_id_values = _normalise_ids(finding_ids, "finding_ids")
    failure_reason = _normalise_failure_reason(last_failure_reason)
    await _begin_write(db)
    job = await _load_job(db, job_id.strip())
    artifacts = await _load_artifacts(db, [current_artifact_id.strip(), *candidate_ids])
    if len(artifacts) != 1 + len(candidate_ids):
        raise ReviewValidationError("review references a missing artifact")
    current = artifacts.get(current_artifact_id.strip())
    candidates = [artifacts[candidate_id] for candidate_id in candidate_ids]
    _validate_artifact_provenance(
        job, shot_id, current, candidates, require_current=True
    )
    findings_by_id = await _load_findings(db, finding_id_values)
    if len(findings_by_id) != len(finding_id_values):
        raise ReviewValidationError("review references a missing finding")
    findings = [findings_by_id[finding_id] for finding_id in finding_id_values]
    _validate_finding_provenance(
        job,
        shot_id,
        findings,
        [current_artifact_id.strip(), *candidate_ids],
        require_exception=True,
    )

    existing = await db.scalar(
        select(ReviewItemRecord)
        .where(
            ReviewItemRecord.job_id == job.id,
            ReviewItemRecord.current_artifact_id == current_artifact_id.strip(),
            ReviewItemRecord.status == "pending",
        )
        .order_by(ReviewItemRecord.created_at.desc(), ReviewItemRecord.id.desc())
        .limit(1)
    )
    if existing is not None:
        try:
            _validate_review_record(existing)
        except ReviewValidationError:
            raise ReviewConflictError("stored pending review is invalid") from None
        if (
            existing.shot_id == shot_id
            and existing.candidate_artifact_ids == candidate_ids
            and existing.finding_ids == finding_id_values
            and existing.resume_from == resume_from
            and existing.retry_count == retry_count
            and existing.accumulated_cost == float(accumulated_cost)
            and existing.last_failure_reason == failure_reason
        ):
            job.publishable = False
            await db.flush()
            return existing
        raise ReviewConflictError("a pending review already exists for this artifact")

    review = ReviewItemRecord(
        job_id=job.id,
        shot_id=shot_id,
        current_artifact_id=current_artifact_id.strip(),
        candidate_artifact_ids=candidate_ids,
        finding_ids=finding_id_values,
        status="pending",
        retry_count=retry_count,
        accumulated_cost=float(accumulated_cost),
        last_failure_reason=failure_reason,
        resume_from=resume_from,
    )
    try:
        async with db.begin_nested():
            db.add(review)
            await db.flush([review])
    except IntegrityError:
        existing = await db.scalar(
            select(ReviewItemRecord)
            .where(
                ReviewItemRecord.job_id == job.id,
                ReviewItemRecord.current_artifact_id == current_artifact_id.strip(),
                ReviewItemRecord.status == "pending",
            )
            .order_by(ReviewItemRecord.created_at.desc(), ReviewItemRecord.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if existing is None:
            raise ReviewConflictError("review enqueue changed concurrently") from None
        try:
            _validate_review_record(existing)
        except ReviewValidationError:
            raise ReviewConflictError("stored pending review is invalid") from None
        if not (
            existing.shot_id == shot_id
            and existing.candidate_artifact_ids == candidate_ids
            and existing.finding_ids == finding_id_values
            and existing.resume_from == resume_from
            and existing.retry_count == retry_count
            and existing.accumulated_cost == float(accumulated_cost)
            and existing.last_failure_reason == failure_reason
        ):
            raise ReviewConflictError(
                "a pending review already exists for this artifact"
            ) from None
        review = existing
    except OperationalError as exc:
        if _dialect_name(db) == "sqlite" and "database is locked" in str(exc).lower():
            raise ReviewConflictError("review enqueue changed concurrently") from None
        raise
    job.publishable = False
    await db.flush()
    return review


async def list_reviews(
    db: AsyncSession,
    *,
    status: Optional[str] = None,
    domain: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[ReviewItemRecord]:
    """List review rows using allow-listed filters and deterministic ordering."""
    if status is not None and status not in REVIEW_STATUSES:
        raise ReviewValidationError("review status filter is invalid")
    if domain is not None and domain not in REVIEW_DOMAINS:
        raise ReviewValidationError("review domain filter is invalid")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ReviewValidationError("review list limit is invalid")
    if (
        not isinstance(offset, int)
        or isinstance(offset, bool)
        or not 0 <= offset <= 10000
    ):
        raise ReviewValidationError("review list offset is invalid")
    statement = select(ReviewItemRecord).join(
        ProductionJob, ProductionJob.id == ReviewItemRecord.job_id
    )
    if status is not None:
        statement = statement.where(ReviewItemRecord.status == status)
    if domain is not None:
        statement = statement.where(ProductionJob.domain == domain)
    statement = statement.order_by(
        ReviewItemRecord.created_at.asc(), ReviewItemRecord.id.asc()
    ).offset(offset).limit(limit)
    return list((await db.execute(statement)).scalars().all())


def _resolution_for_action(
    action: str,
    *,
    artifact_version_id: Optional[str],
    prompt: Optional[str],
    provider_config_id: Optional[int],
) -> Tuple[str, Dict[str, Any], Optional[str]]:
    if action not in REVIEW_ACTIONS:
        raise ReviewActionValidationError("review action is invalid")
    if action == "accept":
        if not isinstance(artifact_version_id, str) or not artifact_version_id.strip():
            raise ReviewActionValidationError("accept requires artifact_version_id")
        return (
            "accepted",
            {"action": "accept", "artifact_version_id": artifact_version_id.strip()},
            "compose",
        )
    if action == "regenerate":
        return (
            "regenerate_requested",
            {"action": "regenerate", "strategy": "new_seed"},
            None,
        )
    if action == "edit_prompt":
        if not isinstance(prompt, str) or not prompt.strip():
            raise ReviewActionValidationError("edit_prompt requires prompt")
        cleaned = prompt.strip()
        if len(cleaned) > 12000 or any(
            ord(character) < 32 and character not in "\n\r\t" for character in cleaned
        ):
            raise ReviewActionValidationError("prompt contains unsupported characters")
        return (
            "regenerate_requested",
            {"action": "edit_prompt", "strategy": "edit_prompt", "prompt": cleaned},
            None,
        )
    if action == "switch_model":
        if (
            not isinstance(provider_config_id, int)
            or isinstance(provider_config_id, bool)
            or provider_config_id < 1
        ):
            raise ReviewActionValidationError("switch_model requires provider_config_id")
        return (
            "regenerate_requested",
            {
                "action": "switch_model",
                "strategy": "switch_model",
                "provider_config_id": provider_config_id,
            },
            None,
        )
    return "abandoned", {"action": "abandon"}, None


def _validate_review_record(review: ReviewItemRecord) -> None:
    """Fail closed when persisted review state cannot have been service-produced."""
    if review.status not in REVIEW_STATUSES:
        raise ReviewValidationError("stored review status is invalid")
    if review.resume_from not in _RESUME_POINTS:
        raise ReviewValidationError("stored review resume point is invalid")
    if (
        not isinstance(review.retry_count, int)
        or isinstance(review.retry_count, bool)
        or review.retry_count < 0
    ):
        raise ReviewValidationError("stored review retry count is invalid")
    if (
        isinstance(review.accumulated_cost, bool)
        or not isinstance(review.accumulated_cost, (int, float))
        or not math.isfinite(float(review.accumulated_cost))
        or review.accumulated_cost < 0
    ):
        raise ReviewValidationError("stored review accumulated cost is invalid")
    if review.last_failure_reason != _normalise_failure_reason(
        review.last_failure_reason
    ):
        raise ReviewValidationError("stored review failure reason is invalid")
    if not isinstance(review.created_at, datetime):
        raise ReviewValidationError("stored review creation time is invalid")

    candidate_ids = _validate_persisted_ids(
        review.candidate_artifact_ids, "candidate_artifact_ids"
    )
    _validate_persisted_ids(review.finding_ids, "finding_ids")
    if review.status == "pending":
        if review.resolution is not None or review.resolved_at is not None:
            raise ReviewValidationError("pending review contains a resolution")
        return

    if not isinstance(review.resolved_at, datetime):
        raise ReviewValidationError("resolved review is missing resolution time")
    if review.resolved_at < review.created_at:
        raise ReviewValidationError("stored review timestamps are inconsistent")
    if not isinstance(review.resolution, Mapping):
        raise ReviewValidationError("resolved review is missing resolution metadata")

    resolution = review.resolution
    action = resolution.get("action")
    keys = set(resolution)
    if review.status == "accepted":
        artifact_id = resolution.get("artifact_version_id")
        if (
            keys != {"action", "artifact_version_id"}
            or action != "accept"
            or not isinstance(artifact_id, str)
            or not artifact_id.strip()
            or artifact_id != artifact_id.strip()
            or artifact_id not in candidate_ids
            or review.resume_from != "compose"
        ):
            raise ReviewValidationError("stored accept resolution is invalid")
        return
    if review.status == "abandoned":
        if keys != {"action"} or action != "abandon":
            raise ReviewValidationError("stored abandon resolution is invalid")
        return

    if action == "regenerate":
        valid = keys == {"action", "strategy"} and resolution.get("strategy") == "new_seed"
    elif action == "edit_prompt":
        prompt = resolution.get("prompt")
        valid = (
            keys == {"action", "strategy", "prompt"}
            and resolution.get("strategy") == "edit_prompt"
            and isinstance(prompt, str)
            and bool(prompt.strip())
            and prompt == prompt.strip()
            and len(prompt) <= 12000
            and not any(
                ord(character) < 32 and character not in "\n\r\t"
                for character in prompt
            )
        )
    elif action == "switch_model":
        provider_config_id = resolution.get("provider_config_id")
        valid = (
            keys == {"action", "strategy", "provider_config_id"}
            and resolution.get("strategy") == "switch_model"
            and isinstance(provider_config_id, int)
            and not isinstance(provider_config_id, bool)
            and provider_config_id >= 1
        )
    else:
        valid = False
    if not valid:
        raise ReviewValidationError("stored regeneration resolution is invalid")


def _service_type_for_artifact(kind: str) -> Optional[str]:
    value = (kind or "").strip().lower()
    if "video" in value or value in {"clip", "composite", "render"}:
        return "video"
    if "image" in value or value in {"frame", "visual", "visual_asset"}:
        return "image"
    if any(marker in value for marker in ("audio", "voice", "tts")):
        return "tts"
    if any(marker in value for marker in ("fact", "script", "text", "caption")):
        return "text"
    return None


async def resolve_review(
    db: AsyncSession,
    review_id: str,
    action: str,
    *,
    artifact_version_id: Optional[str] = None,
    prompt: Optional[str] = None,
    provider_config_id: Optional[int] = None,
) -> ReviewItemRecord:
    """Resolve one pending item atomically, with idempotent identical retries."""
    if not isinstance(review_id, str) or not review_id.strip():
        raise ReviewNotFoundError("review item not found")
    target_status, resolution, forced_resume = _resolution_for_action(
        action,
        artifact_version_id=artifact_version_id,
        prompt=prompt,
        provider_config_id=provider_config_id,
    )
    await _begin_write(db)
    statement = select(ReviewItemRecord).where(ReviewItemRecord.id == review_id.strip())
    if _dialect_name(db) != "sqlite":
        statement = statement.with_for_update()
    review = await db.scalar(statement.execution_options(populate_existing=True))
    if review is None:
        raise ReviewNotFoundError("review item not found")
    _validate_review_record(review)

    if review.status != "pending":
        if review.status == target_status and review.resolution == resolution:
            return review
        raise ReviewConflictError("review item has already been resolved")

    job, current, candidates, findings = await _review_evidence(
        db, review, require_current=True
    )
    if action == "accept":
        candidates_by_id = {candidate.id: candidate for candidate in candidates}
        assert artifact_version_id is not None
        selected_candidate = candidates_by_id.get(artifact_version_id)
        if selected_candidate is None:
            raise ReviewActionValidationError(
                "artifact is not a candidate for this review"
            )
        if selected_candidate.is_stale:
            raise ReviewActionValidationError("selected candidate artifact is stale")
    if action == "switch_model":
        provider_config = await db.get(AIConfig, provider_config_id)
        if provider_config is None:
            raise ReviewActionValidationError("provider configuration not found")
        expected_service = _service_type_for_artifact(current.kind)
        if expected_service is None or provider_config.service_type != expected_service:
            raise ReviewActionValidationError(
                "provider configuration does not match the reviewed artifact"
            )

    if action == "abandon" and any(_is_blocking_finding(finding) for finding in findings):
        allowed_to_fail = {
            "pending",
            "running",
            "quality_check",
            "retrying",
            "review_required",
        }
        if job.status not in allowed_to_fail and job.status != "failed":
            raise ReviewConflictError("production job cannot be abandoned from its state")

    resolved_at = datetime.utcnow()
    values: Dict[str, Any] = {
        "status": target_status,
        "resolution": copy.deepcopy(resolution),
        "resolved_at": resolved_at,
    }
    if forced_resume is not None:
        values["resume_from"] = forced_resume
    result = await db.execute(
        update(ReviewItemRecord)
        .where(
            ReviewItemRecord.id == review.id,
            ReviewItemRecord.status == "pending",
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.expire(review)
        raise ReviewConflictError("review item changed concurrently")

    if action == "accept":
        assert artifact_version_id is not None
        adopted = await adopt_artifact(db, artifact_version_id)
        adopted.status = "accepted"
        job.publishable = False
        job.is_stale = True
    elif action == "abandon" and any(_is_blocking_finding(finding) for finding in findings):
        job.status = "failed"
        job.publishable = False
        job.error_code = "review.abandoned"
        job.error_context = {"review_id": review.id}

    await db.flush()
    await db.refresh(review)
    return review


def _artifact_payload(artifact: ArtifactVersion) -> Dict[str, Any]:
    payload = {
        "id": artifact.id,
        "job_id": artifact.job_id,
        "shot_id": artifact.shot_id,
        "kind": artifact.kind,
        "parent_version_id": artifact.parent_version_id,
        "provider": artifact.provider,
        "model": artifact.model,
        "model_version": artifact.model_version,
        "dependency_ids": public_payload(list(artifact.dependency_ids or [])),
        "media_fingerprint": artifact.media_fingerprint,
        "estimated_cost": artifact.estimated_cost,
        "actual_cost": artifact.actual_cost,
        "retry_reason": artifact.retry_reason,
        "is_current": artifact.is_current,
        "is_stale": artifact.is_stale,
        "status": artifact.status,
        "created_at": artifact.created_at.isoformat(),
    }
    safe_url = _safe_storage_url(artifact.path)
    if safe_url is not None:
        payload["url"] = safe_url
    return public_payload(payload)


def _finding_payload(finding: QualityFindingRecord) -> Dict[str, Any]:
    return {
        "id": finding.id,
        "artifact_version_id": finding.artifact_version_id,
        "shot_id": finding.shot_id,
        "code": finding.code,
        "severity": finding.severity,
        "detector": finding.detector,
        "payload": public_payload(finding.payload),
        "blocks_publish": finding.blocks_publish,
        "created_at": finding.created_at.isoformat(),
    }


def _resolution_payload(resolution: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if resolution is None:
        return None
    allowed = {
        "action",
        "strategy",
        "artifact_version_id",
        "provider_config_id",
    }
    return public_payload(
        {key: resolution[key] for key in allowed if key in resolution}
    )


async def review_payload(db: AsyncSession, review: ReviewItemRecord) -> Dict[str, Any]:
    """Hydrate a review response without trusting raw JSON id references."""
    _validate_review_record(review)
    job, current, candidates, findings = await _review_evidence(
        db, review, require_current=review.status == "pending"
    )
    payload = {
        "id": review.id,
        "job_id": review.job_id,
        "domain": job.domain,
        "shot_id": review.shot_id,
        "status": review.status,
        "current_artifact_id": review.current_artifact_id,
        "candidate_artifact_ids": list(review.candidate_artifact_ids or []),
        "finding_ids": list(review.finding_ids or []),
        "current_artifact": _artifact_payload(current),
        "candidate_artifacts": [_artifact_payload(item) for item in candidates],
        "findings": [_finding_payload(item) for item in findings],
        "retry_count": review.retry_count,
        "accumulated_cost": review.accumulated_cost,
        "last_failure_reason": review.last_failure_reason,
        "resume_from": review.resume_from,
        "resolution": _resolution_payload(review.resolution),
        "created_at": review.created_at.isoformat(),
        "resolved_at": review.resolved_at.isoformat() if review.resolved_at else None,
    }
    return public_payload(payload)


__all__ = [
    "REVIEW_DOMAINS",
    "REVIEW_STATUSES",
    "ReviewConflictError",
    "ReviewActionValidationError",
    "ReviewNotFoundError",
    "ReviewValidationError",
    "enqueue_review",
    "list_reviews",
    "public_payload",
    "resolve_review",
    "review_payload",
]
