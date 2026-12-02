"""Canonical write guard for character consistency (P0-A).

Concentrates the three invariants that every canonical writer must go through:

* **locked**     - a ``confirmed`` sheet cannot be mutated in place; callers get
                   ``SHEET_LOCKED`` (409) and must ``unlock`` (new revision).
* **CAS**        - optimistic concurrency on ``sheet_row_version`` (parent row)
                   and equality on ``sheet_revision`` (business generation).
* **provenance** - every generated media asset is recorded immutably and the
                   ``is_current`` pointer is flipped atomically.

The heavy state machines (view accept/reject, lease fencing, embedding binding)
belong to P0-B/C; this module only provides the reusable primitives + errors.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character import Character
from ..models.character_consistency import AssetProvenance

_OWNER_FIELDS = ("project_id", "episode_id", "storyboard_id", "character_id")


# --------------------------------------------------------------------------- #
# Errors (each carries a stable code + HTTP semantics + structured details)
# --------------------------------------------------------------------------- #
class GuardError(Exception):
    """Base domain error.

    Carries structured attributes so the HTTP exception handler can emit the
    canonical ``ErrorResponse`` body (§2.2) without parsing the message.
    """

    code = "GUARD_ERROR"
    status_code = 409
    retryable = False

    def __init__(
        self,
        message: Optional[str] = None,
        *,
        details: Optional[dict] = None,
        task_id: Optional[int] = None,
        retryable: Optional[bool] = None,
    ):
        super().__init__(message or self.code)
        self.message = message or self.code
        self.details: dict = details or {}
        self.task_id = task_id
        if retryable is not None:
            self.retryable = retryable


class CharacterNotFound(GuardError):
    code = "CHARACTER_NOT_FOUND"
    status_code = 404
    retryable = False


class SheetLocked(GuardError):
    code = "SHEET_LOCKED"
    status_code = 409
    retryable = False


class RevisionConflict(GuardError):
    code = "REVISION_CONFLICT"
    status_code = 409
    retryable = True


class RowVersionConflict(GuardError):
    code = "ROW_VERSION_CONFLICT"
    status_code = 409
    retryable = True


class ProvenanceOwnerError(GuardError):
    code = "PROVENANCE_OWNER_INVALID"
    status_code = 422
    retryable = False


class ProvenanceRequired(GuardError):
    code = "PROVENANCE_REQUIRED"
    status_code = 422
    retryable = False


class ViewNotFound(GuardError):
    code = "VIEW_NOT_FOUND"
    status_code = 404
    retryable = False


class ViewStateConflict(GuardError):
    code = "VIEW_STATE_CONFLICT"
    status_code = 409
    retryable = True


class StaleDependency(GuardError):
    code = "STALE_DEPENDENCY"
    status_code = 409
    retryable = True


class ActiveTaskExists(GuardError):
    code = "ACTIVE_TASK_EXISTS"
    status_code = 409
    retryable = True


class ConfirmPreconditionFailed(GuardError):
    code = "CONFIRM_PRECONDITION_FAILED"
    status_code = 409
    retryable = False


class FaceNotDetected(GuardError):
    code = "FACE_NOT_DETECTED"
    status_code = 422
    retryable = False


class EmbeddingRevisionStale(GuardError):
    code = "EMBEDDING_REVISION_STALE"
    status_code = 409
    retryable = False


class EmbeddingCorrupt(GuardError):
    code = "EMBEDDING_CORRUPT"
    status_code = 422
    retryable = False


class TargetSetMismatch(GuardError):
    code = "TARGET_SET_MISMATCH"
    status_code = 409
    retryable = True


class CharacterNameConflict(GuardError):
    code = "CHARACTER_NAME_CONFLICT"
    status_code = 422
    retryable = False


class TaskNotFound(GuardError):
    code = "TASK_NOT_FOUND"
    status_code = 404
    retryable = False


class CapabilityProfileRequired(GuardError):
    code = "CAPABILITY_PROFILE_REQUIRED"
    status_code = 503
    retryable = False


class ProjectNotFound(GuardError):
    code = "PROJECT_NOT_FOUND"
    status_code = 404
    retryable = False


class AppearanceParseFailed(GuardError):
    code = "APPEARANCE_PARSE_FAILED"
    status_code = 422
    retryable = False


# --------------------------------------------------------------------------- #
# Guards
# --------------------------------------------------------------------------- #
async def load_character(session: AsyncSession, character_id: int) -> Character:
    character = await session.get(Character, character_id)
    if character is None:
        raise CharacterNotFound(f"character {character_id} not found")
    return character


def _cas_details(
    character: Character,
    expected_sheet_revision: Optional[int],
    expected_row_version: Optional[int],
) -> dict:
    return {
        "character_id": character.id,
        "expected_sheet_revision": expected_sheet_revision,
        "current_sheet_revision": character.sheet_revision,
        "expected_row_version": expected_row_version,
        "current_row_version": character.sheet_row_version,
    }


async def guard_sheet_writable(
    session: AsyncSession,
    character_id: int,
    *,
    expected_sheet_revision: Optional[int] = None,
    expected_row_version: Optional[int] = None,
) -> Character:
    """Reject writes to a confirmed sheet or on stale revision/row version.

    A ``confirmed`` sheet is locked: it must be unlocked (bumping to a new
    revision) before any further canonical mutation.
    """
    character = await load_character(session, character_id)
    details = _cas_details(character, expected_sheet_revision, expected_row_version)

    if character.sheet_phase == "confirmed":
        raise SheetLocked(
            f"character {character_id} sheet is confirmed (revision "
            f"{character.sheet_revision}); unlock before writing",
            details=details,
        )
    if (
        expected_sheet_revision is not None
        and character.sheet_revision != expected_sheet_revision
    ):
        raise RevisionConflict(
            f"expected sheet_revision={expected_sheet_revision}, "
            f"found {character.sheet_revision}",
            details=details,
        )
    if (
        expected_row_version is not None
        and character.sheet_row_version != expected_row_version
    ):
        raise RowVersionConflict(
            f"expected sheet_row_version={expected_row_version}, "
            f"found {character.sheet_row_version}",
            details=details,
        )
    return character


async def cas_update_character_sheet(
    session: AsyncSession,
    character_id: int,
    expected_row_version: int,
    *,
    check_locked: bool = True,
    **fields: Any,
) -> int:
    """Compare-and-swap update of ``characters`` sheet fields.

    Applies ``fields`` only when ``sheet_row_version`` still equals
    ``expected_row_version``, atomically bumping it by one. Returns the new
    ``sheet_row_version``. Raises :class:`RowVersionConflict` on a stale write
    and :class:`SheetLocked` when the current sheet is confirmed.
    """
    if check_locked:
        # Load first so a confirmed sheet is reported as SHEET_LOCKED rather
        # than a generic row-version conflict.
        await guard_sheet_writable(
            session, character_id, expected_row_version=expected_row_version
        )

    values = dict(fields)
    values["sheet_row_version"] = expected_row_version + 1
    result = await session.execute(
        update(Character)
        .where(
            Character.id == character_id,
            Character.sheet_row_version == expected_row_version,
        )
        .values(**values)
    )
    if result.rowcount == 0:
        # Either the row vanished or another writer moved row_version first.
        exists = await session.get(Character, character_id)
        if exists is None:
            raise CharacterNotFound(f"character {character_id} not found")
        raise RowVersionConflict(
            f"expected sheet_row_version={expected_row_version}, "
            f"found {exists.sheet_row_version}",
            details=_cas_details(exists, None, expected_row_version),
        )
    # Keep the identity-mapped object in sync for the caller.
    obj = await session.get(Character, character_id)
    return obj.sheet_row_version if obj is not None else expected_row_version + 1


async def record_provenance(
    session: AsyncSession,
    *,
    artifact_id: str,
    kind: str,
    generator: str,
    project_id: Optional[int] = None,
    episode_id: Optional[int] = None,
    storyboard_id: Optional[int] = None,
    character_id: Optional[int] = None,
    url: Optional[str] = None,
    task_id: Optional[int] = None,
    capability_profile_version: Optional[str] = None,
    generation_token: Optional[int] = None,
    ref_sheet_revision: Optional[int] = None,
    ref_sheet_view_id: Optional[str] = None,
    ref_upload_id: Optional[str] = None,
    ref_asset_sha256: Optional[str] = None,
    ref_kind: Optional[str] = None,
    asset_sha256: Optional[str] = None,
    is_current: bool = True,
    generated_at: Optional[datetime] = None,
    require_media: bool = False,
    refs: Optional[list[dict]] = None,
    source_op: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> AssetProvenance:
    """Insert an immutable provenance row and (optionally) flip the current pointer.

    Exactly one owner id must be provided. When ``is_current`` is true, any prior
    current artifact of the same owner + kind is demoted in the same transaction.

    When ``require_media`` is set, enforce the P0-B fail-closed contract (§8.3):
    generated media must carry artifact_id/kind/generator/generated_at/url/
    asset_sha256/task_id; derived sheet views must carry front ref fields; and
    identity-critical sheet views must have a capability profile version.

    P0-C compatibility adapter (§3.1): the flat ``ref_*`` columns are retained for
    P0-B history reads, but when ``refs``/``source_op``/``metadata`` are supplied
    the canonical per-ref rows are written to ``media_artifact_refs`` (same
    transaction) via :mod:`app.services.media_artifact`, so new writers never
    maintain a second current/ref state machine.
    """
    if require_media:
        missing = [
            field
            for field, value in (
                ("artifact_id", artifact_id),
                ("kind", kind),
                ("generator", generator),
                ("url", url),
                ("asset_sha256", asset_sha256),
                ("task_id", task_id),
            )
            if not value
        ]
        if missing:
            raise ProvenanceRequired(
                f"generated media provenance missing required fields: {missing}",
                details={"missing": missing},
            )
        if kind == "sheet_view":
            if capability_profile_version is None:
                raise CapabilityProfileRequired(
                    "identity-critical sheet view requires capability_profile_version"
                )
            if ref_kind is not None:
                ref_missing = [
                    field
                    for field, value in (
                        ("ref_sheet_revision", ref_sheet_revision),
                        ("ref_sheet_view_id", ref_sheet_view_id),
                        ("ref_asset_sha256", ref_asset_sha256),
                    )
                    if value is None
                ]
                if ref_missing:
                    raise ProvenanceRequired(
                        f"derived sheet view missing front ref fields: {ref_missing}",
                        details={"missing": ref_missing},
                    )

    owners = {
        "project_id": project_id,
        "episode_id": episode_id,
        "storyboard_id": storyboard_id,
        "character_id": character_id,
    }
    non_null = [k for k, v in owners.items() if v is not None]
    if len(non_null) != 1:
        raise ProvenanceOwnerError(
            f"exactly one owner FK required, got {non_null or 'none'}"
        )

    if is_current and character_id is not None:
        await session.execute(
            update(AssetProvenance)
            .where(
                AssetProvenance.character_id == character_id,
                AssetProvenance.kind == kind,
                AssetProvenance.is_current == True,  # noqa: E712
            )
            .values(is_current=False)
        )

    row = AssetProvenance(
        artifact_id=artifact_id,
        kind=kind,
        generator=generator,
        project_id=project_id,
        episode_id=episode_id,
        storyboard_id=storyboard_id,
        character_id=character_id,
        url=url,
        task_id=task_id,
        capability_profile_version=capability_profile_version,
        generation_token=generation_token,
        ref_sheet_revision=ref_sheet_revision,
        ref_sheet_view_id=ref_sheet_view_id,
        ref_upload_id=ref_upload_id,
        ref_asset_sha256=ref_asset_sha256,
        ref_kind=ref_kind,
        asset_sha256=asset_sha256,
        is_current=is_current,
        generated_at=generated_at or datetime.utcnow(),
    )
    session.add(row)
    await session.flush()

    # P0-C: delegate canonical per-ref rows + structured metadata to the single
    # media-artifact owner. Only engaged when a new-contract caller opts in.
    if refs is not None or source_op is not None or metadata is not None:
        from .media_artifact import compute_refs_hash, redact_metadata
        from ..models.character_consistency import MediaArtifactRef

        ref_list = list(refs or [])
        meta = redact_metadata(metadata)
        meta.update(
            {
                "source_op": source_op,
                "refs_hash": compute_refs_hash(ref_list),
                "refs_count": sum(
                    1 for r in ref_list if r.get("disposition", "kept") == "kept"
                ),
            }
        )
        row.metadata_json = meta
        for position, ref in enumerate(ref_list):
            session.add(
                MediaArtifactRef(
                    artifact_id=artifact_id,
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


__all__ = [
    "GuardError",
    "CharacterNotFound",
    "SheetLocked",
    "RevisionConflict",
    "RowVersionConflict",
    "ProvenanceOwnerError",
    "ProvenanceRequired",
    "ViewNotFound",
    "ViewStateConflict",
    "StaleDependency",
    "ActiveTaskExists",
    "ConfirmPreconditionFailed",
    "FaceNotDetected",
    "EmbeddingRevisionStale",
    "EmbeddingCorrupt",
    "TargetSetMismatch",
    "CharacterNameConflict",
    "TaskNotFound",
    "CapabilityProfileRequired",
    "ProjectNotFound",
    "AppearanceParseFailed",
    "load_character",
    "guard_sheet_writable",
    "cas_update_character_sheet",
    "record_provenance",
]
