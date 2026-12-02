"""Canonical media-artifact service (P0-C §3.1 / §6.7).

This is the *single* owner of the artifact / ref / current-pointer / stale /
freshness semantics for first-frame / video / composed-video media. It replaces
the older per-subsystem ``is_current`` logic (comic production_state) and the
flat ``ref_*`` provenance columns (P0-B) with:

* ``AssetProvenance``      - the canonical artifact main row (one owner FK).
* ``MediaArtifactRef``     - per-ref kept/dropped rows (multi-character / multi
                             view / compose input).

Two-phase write (finalize CAS, §6.7):

1. :func:`record_artifact` inserts a *provisional* artifact (``is_current=False``)
   plus all kept/dropped refs, and records the ``generation_token`` +
   ``refs_hash`` snapshot in ``metadata``.
2. :func:`finalize_artifact` re-checks the generation token and the refs hash
   (CAS), demotes any prior current of the same owner+kind, and flips
   ``is_current=True``.

Everything a caller can read back (:func:`list_history`, :func:`freshness`, the
router) is redacted: it never returns a data URI, wire bytes, ``Authorization``
header, provider secret, or the full prompt — only structured summaries.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character import Character
from ..models.character_consistency import AssetProvenance, MediaArtifactRef
from ..models.storyboard import Storyboard, storyboard_characters
from .character_guard import GuardError

_OWNER_FIELDS = ("project_id", "episode_id", "storyboard_id", "character_id")

# Keys that must never survive into any API/log surface (§2.x redaction).
_SENSITIVE_METADATA_KEYS = frozenset(
    {
        "data_uri",
        "data_uris",
        "wire",
        "wire_bytes_raw",
        "prompt",
        "prompt_payload",
        "authorization",
        "api_key",
        "reference_values",
    }
)


# --------------------------------------------------------------------------- #
# Errors (mapped to §7.2 error codes by the shared GuardError handler)
# --------------------------------------------------------------------------- #
class ArtifactStale(GuardError):
    code = "ARTIFACT_STALE"
    status_code = 409
    retryable = True


class ArtifactNotFound(GuardError):
    code = "ARTIFACT_NOT_FOUND"
    status_code = 404
    retryable = False


class StoryboardNotFound(GuardError):
    code = "STORYBOARD_NOT_FOUND"
    status_code = 404
    retryable = False


class InvalidArtifactKind(GuardError):
    code = "INVALID_ARTIFACT_KIND"
    status_code = 422
    retryable = False


class GenerationTokenConflict(GuardError):
    code = "GENERATION_TOKEN_CONFLICT"
    status_code = 409
    retryable = True


class RefsHashConflict(GuardError):
    code = "REFERENCE_REVISION_CHANGED"
    status_code = 409
    retryable = True


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def compute_refs_hash(refs: Iterable[dict]) -> str:
    """Deterministic hash over the *kept* refs (position + asset sha256).

    Dropped refs never enter the freshness identity: only what was actually
    sent (``disposition='kept'``) can change the produced artifact.
    """
    kept = sorted(
        (
            (int(r.get("position", 0)), str(r.get("ref_asset_sha256", "")))
            for r in refs
            if r.get("disposition", "kept") == "kept"
        )
    )
    blob = json.dumps(kept, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def redact_metadata(metadata: Optional[dict]) -> dict:
    """Strip any sensitive key (data URI / wire / prompt / secret) recursively."""
    if not metadata:
        return {}
    safe: dict = {}
    for key, value in metadata.items():
        if key.lower() in _SENSITIVE_METADATA_KEYS:
            continue
        if isinstance(value, dict):
            safe[key] = redact_metadata(value)
        else:
            safe[key] = value
    return safe


def _owner_kwargs(**owner: Optional[int]) -> dict:
    present = {k: v for k, v in owner.items() if k in _OWNER_FIELDS and v is not None}
    if len(present) != 1:
        raise GuardError(
            f"exactly one owner FK required, got {list(present) or 'none'}",
        )
    return present


def _owner_filter(stmt, owner: dict):
    (field, value), = owner.items()
    return stmt.where(getattr(AssetProvenance, field) == value)


def artifact_status(row: AssetProvenance) -> str:
    if row.is_stale:
        return "stale"
    if row.is_current:
        return "current"
    return "provisional"


# --------------------------------------------------------------------------- #
# Write path
# --------------------------------------------------------------------------- #
async def record_artifact(
    session: AsyncSession,
    *,
    kind: str,
    generator: str,
    refs: Optional[list[dict]] = None,
    generation_token: Optional[int] = None,
    source_op: Optional[str] = None,
    task_id: Optional[int] = None,
    url: Optional[str] = None,
    asset_sha256: Optional[str] = None,
    capability_profile_version: Optional[str] = None,
    metadata: Optional[dict] = None,
    project_id: Optional[int] = None,
    episode_id: Optional[int] = None,
    storyboard_id: Optional[int] = None,
    character_id: Optional[int] = None,
    artifact_id: Optional[str] = None,
) -> AssetProvenance:
    """Insert a *provisional* artifact (``is_current=False``) plus all refs.

    The current pointer is only flipped by :func:`finalize_artifact` after a CAS
    re-check, so a provider round-trip never leaves a half-written current row.
    Returns the inserted :class:`AssetProvenance`.
    """
    owner = _owner_kwargs(
        project_id=project_id,
        episode_id=episode_id,
        storyboard_id=storyboard_id,
        character_id=character_id,
    )
    refs = list(refs or [])
    refs_hash = compute_refs_hash(refs)

    import uuid as _uuid

    aid = artifact_id or _uuid.uuid4().hex
    meta = redact_metadata(metadata)
    meta.update(
        {
            "source_op": source_op,
            "refs_hash": refs_hash,
            "refs_count": sum(1 for r in refs if r.get("disposition", "kept") == "kept"),
            "finalized_at": None,
        }
    )

    row = AssetProvenance(
        artifact_id=aid,
        kind=kind,
        generator=generator,
        url=url,
        asset_sha256=asset_sha256,
        task_id=task_id,
        capability_profile_version=capability_profile_version,
        generation_token=generation_token,
        is_current=False,
        is_stale=False,
        generated_at=datetime.utcnow(),
        metadata_json=meta,
        **owner,
    )
    session.add(row)
    await session.flush()

    for position, ref in enumerate(refs):
        session.add(
            MediaArtifactRef(
                artifact_id=aid,
                character_id=ref.get("character_id"),
                ref_sheet_revision=ref.get("ref_sheet_revision"),
                ref_sheet_view_id=ref.get("ref_sheet_view_id"),
                ref_upload_id=ref.get("ref_upload_id"),
                source_artifact_id=ref.get("source_artifact_id"),
                ref_asset_sha256=ref["ref_asset_sha256"],
                ref_kind=ref["ref_kind"],
                disposition=ref.get("disposition", "kept"),
                drop_reason=ref.get("drop_reason"),
                position=ref.get("position", position),
            )
        )
    await session.flush()
    return row


async def finalize_artifact(
    session: AsyncSession,
    artifact_id: str,
    generation_token: Optional[int],
    expected_refs_hash: str,
) -> AssetProvenance:
    """CAS the provisional artifact into ``is_current`` (§6.7).

    Double check: the captured ``generation_token`` must still match, and the
    stored ``refs_hash`` snapshot must equal ``expected_refs_hash``. Any mismatch
    fences the late result (it stays non-current history) and raises a structured
    409 rather than silently overwriting the current pointer.
    """
    row = await _get_artifact(session, artifact_id)

    if generation_token is not None and row.generation_token != generation_token:
        raise GenerationTokenConflict(
            "generation token changed before finalize",
            details={
                "artifact_id": artifact_id,
                "captured_generation_token": generation_token,
                "current_generation_token": row.generation_token,
            },
        )

    stored_hash = (row.metadata_json or {}).get("refs_hash")
    if stored_hash != expected_refs_hash:
        raise RefsHashConflict(
            "refs hash changed before finalize",
            details={
                "artifact_id": artifact_id,
                "expected_refs_hash": expected_refs_hash,
                "stored_refs_hash": stored_hash,
            },
        )

    # Demote the prior current of the same owner+kind atomically.
    owner_field = next(f for f in _OWNER_FIELDS if getattr(row, f) is not None)
    await session.execute(
        update(AssetProvenance)
        .where(
            getattr(AssetProvenance, owner_field) == getattr(row, owner_field),
            AssetProvenance.kind == row.kind,
            AssetProvenance.is_current == True,  # noqa: E712
            AssetProvenance.artifact_id != artifact_id,
        )
        .values(is_current=False)
    )

    row.is_current = True
    row.is_stale = False
    meta = dict(row.metadata_json or {})
    meta["finalized_at"] = datetime.utcnow().isoformat()
    row.metadata_json = meta
    await session.flush()
    return row


# --------------------------------------------------------------------------- #
# Read / freshness / stale
# --------------------------------------------------------------------------- #
async def _get_artifact(session: AsyncSession, artifact_id: str) -> AssetProvenance:
    row = (
        await session.execute(
            select(AssetProvenance).where(AssetProvenance.artifact_id == artifact_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise ArtifactNotFound(
            f"artifact {artifact_id} not found", details={"artifact_id": artifact_id}
        )
    return row


async def get_artifact(session: AsyncSession, artifact_id: str) -> AssetProvenance:
    return await _get_artifact(session, artifact_id)


async def get_current_artifact(
    session: AsyncSession, kind: str, **owner: Optional[int]
) -> Optional[AssetProvenance]:
    resolved = _owner_kwargs(**owner)
    stmt = _owner_filter(
        select(AssetProvenance).where(
            AssetProvenance.kind == kind,
            AssetProvenance.is_current == True,  # noqa: E712
        ),
        resolved,
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def require_current_artifact(
    session: AsyncSession,
    kind: str,
    *,
    expected_token: Optional[int] = None,
    **owner: Optional[int],
) -> AssetProvenance:
    """Strong-consistency read: the current artifact must exist, be fresh, and
    match ``expected_token``. Otherwise raise a structured 409 — never fall back
    to a legacy URL as a success signal (§2.2 invariant 5)."""
    row = await get_current_artifact(session, kind, **owner)
    if row is None:
        raise ArtifactStale(
            f"no current {kind} artifact",
            details={"kind": kind, **{k: v for k, v in owner.items() if v is not None}},
        )
    if row.is_stale:
        raise ArtifactStale(
            f"current {kind} artifact is stale",
            details={"artifact_id": row.artifact_id, "stale_reason": row.stale_reason},
        )
    if expected_token is not None and row.generation_token != expected_token:
        raise GenerationTokenConflict(
            "current artifact generation token mismatch",
            details={
                "artifact_id": row.artifact_id,
                "captured_generation_token": expected_token,
                "current_generation_token": row.generation_token,
            },
        )
    return row


async def freshness(session: AsyncSession, kind: str, **owner: Optional[int]):
    """Return ``(current_artifact_id, generation_token, refs_hash, age_seconds)``
    for the current artifact, or ``None`` when there is no current row."""
    row = await get_current_artifact(session, kind, **owner)
    if row is None:
        return None
    age = (datetime.utcnow() - row.generated_at).total_seconds()
    return (
        row.artifact_id,
        row.generation_token,
        (row.metadata_json or {}).get("refs_hash"),
        age,
    )


async def mark_stale(
    session: AsyncSession,
    reason: str,
    *,
    artifact_id: Optional[str] = None,
    kind: Optional[str] = None,
    **owner: Optional[int],
) -> int:
    """Invalidate the current artifact(s) and keep them as non-current history.

    Either target a specific ``artifact_id`` or the current artifact of an
    ``owner + kind``. Returns the number of rows marked stale.
    """
    if artifact_id is not None:
        row = await _get_artifact(session, artifact_id)
        row.is_current = False
        row.is_stale = True
        row.stale_reason = reason
        await session.flush()
        return 1

    if kind is None:
        raise GuardError("mark_stale requires artifact_id or kind")
    resolved = _owner_kwargs(**owner)
    stmt = _owner_filter(
        select(AssetProvenance).where(
            AssetProvenance.kind == kind,
            AssetProvenance.is_current == True,  # noqa: E712
        ),
        resolved,
    )
    rows = (await session.execute(stmt)).scalars().all()
    for row in rows:
        row.is_current = False
        row.is_stale = True
        row.stale_reason = reason
    await session.flush()
    return len(rows)


async def list_history(
    session: AsyncSession, kind: str, *, limit: int = 50, **owner: Optional[int]
) -> list[AssetProvenance]:
    """All artifacts for an owner+kind, newest first (no data URI / no prompt)."""
    resolved = _owner_kwargs(**owner)
    stmt = _owner_filter(
        select(AssetProvenance).where(AssetProvenance.kind == kind),
        resolved,
    ).order_by(AssetProvenance.generated_at.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def list_refs(session: AsyncSession, artifact_id: str) -> list[MediaArtifactRef]:
    stmt = (
        select(MediaArtifactRef)
        .where(MediaArtifactRef.artifact_id == artifact_id)
        .order_by(MediaArtifactRef.position)
    )
    return list((await session.execute(stmt)).scalars().all())


# --------------------------------------------------------------------------- #
# Consumer stale gate (Batch 7, v3 §8.1 — "URL 非空" is never a success signal)
# --------------------------------------------------------------------------- #
#: The current artifact exists, is fresh and matches the expected token — reuse OK.
REUSE_FRESH = "reuse"
#: The shot has no confirmed cast (legacy); the caller keeps its URL behaviour.
REUSE_LEGACY = "legacy"
#: Identity-critical shot with no fresh current artifact — the URL must NOT be
#: treated as success; the caller must regenerate or reject.
REUSE_STALE = "stale"


async def storyboard_has_confirmed_cast(session: AsyncSession, storyboard_id: int) -> bool:
    """True when the storyboard references at least one ``confirmed`` character.

    Only these *identity-critical* shots enforce the strict artifact stale gate;
    legacy shots (no confirmed cast) keep their backwards-compatible legacy-URL
    behaviour so pre-P0-C pipelines and their tests are undisturbed.
    """
    stmt = (
        select(Character.id)
        .join(storyboard_characters, storyboard_characters.c.character_id == Character.id)
        .where(
            storyboard_characters.c.storyboard_id == storyboard_id,
            Character.sheet_phase == "confirmed",
        )
        .limit(1)
    )
    return (await session.execute(stmt)).first() is not None


async def evaluate_reuse(
    session: AsyncSession,
    *,
    kind: str,
    expected_token: Optional[int] = None,
    mark_stale_current: bool = True,
    **owner: Optional[int],
) -> str:
    """The single stale gate every media consumer must call before treating a
    non-empty legacy URL as a success/reuse signal (Batch 7).

    Returns :data:`REUSE_FRESH`, :data:`REUSE_LEGACY` or :data:`REUSE_STALE`.

    For an identity-critical shot (a storyboard with a confirmed cast) a bare URL
    is never proof of success: when there is no current, non-stale artifact whose
    ``generation_token`` matches ``expected_token`` the gate marks any lingering
    current artifact stale and returns ``REUSE_STALE`` so the consumer regenerates
    or rejects rather than silently succeeding.
    """
    storyboard_id = owner.get("storyboard_id")
    identity_critical = (
        storyboard_id is not None
        and await storyboard_has_confirmed_cast(session, storyboard_id)
    )
    current = await get_current_artifact(session, kind, **owner)
    fresh = (
        current is not None
        and not current.is_stale
        and (expected_token is None or current.generation_token == expected_token)
    )
    if fresh:
        return REUSE_FRESH
    if not identity_critical:
        return REUSE_LEGACY
    if mark_stale_current and current is not None and not current.is_stale:
        await mark_stale(
            session, "url_without_fresh_artifact", kind=kind, **owner
        )
    return REUSE_STALE


async def record_and_finalize_current(
    session: AsyncSession,
    *,
    kind: str,
    generator: str,
    generation_token: Optional[int],
    url: str,
    refs: Optional[list[dict]] = None,
    asset_sha256: Optional[str] = None,
    metadata: Optional[dict] = None,
    task_id: Optional[int] = None,
    source_op: Optional[str] = None,
    **owner: Optional[int],
) -> AssetProvenance:
    """Record a provisional artifact and finalize it as current in one step.

    Consumers that apply a provider URL result (legacy poll/callback paths) use
    this so the legacy URL column is only ever a *mirror* of a canonical current
    artifact — never "directly current" with no provenance (§2.2 invariant 4).
    """
    art = await record_artifact(
        session,
        kind=kind,
        generator=generator,
        refs=refs,
        generation_token=generation_token,
        source_op=source_op,
        task_id=task_id,
        url=url,
        asset_sha256=asset_sha256,
        metadata=metadata,
        **owner,
    )
    stored_hash = (art.metadata_json or {})["refs_hash"]
    await finalize_artifact(
        session,
        art.artifact_id,
        generation_token=generation_token,
        expected_refs_hash=stored_hash,
    )
    return art


def owner_of(row: AssetProvenance) -> tuple[str, int]:
    for field in _OWNER_FIELDS:
        value = getattr(row, field)
        if value is not None:
            return field.removesuffix("_id"), value
    raise GuardError("artifact has no owner")


__all__ = [
    "ArtifactStale",
    "ArtifactNotFound",
    "StoryboardNotFound",
    "InvalidArtifactKind",
    "GenerationTokenConflict",
    "RefsHashConflict",
    "compute_refs_hash",
    "redact_metadata",
    "artifact_status",
    "record_artifact",
    "finalize_artifact",
    "get_artifact",
    "get_current_artifact",
    "require_current_artifact",
    "freshness",
    "mark_stale",
    "list_history",
    "list_refs",
    "owner_of",
    "REUSE_FRESH",
    "REUSE_LEGACY",
    "REUSE_STALE",
    "storyboard_has_confirmed_cast",
    "evaluate_reuse",
    "record_and_finalize_current",
]
