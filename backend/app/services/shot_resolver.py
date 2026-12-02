"""Confirmed-sheet reference resolver + uploaded-reference policy (P0-C Batch 5).

``resolve_shot_references`` turns a storyboard's confirmed cast into the exact,
ordered, immutable list of references the provider is allowed to consume
(§3.6). It reads only the ``character_views`` accepted rows at each character's
confirmed ``sheet_revision`` — never a recursive flatten of
``Character.reference_images`` — and captures a sheet-state snapshot so a later
failure can be verified to have left ``sheet_phase/sheet_revision/
sheet_row_version`` untouched.

Fail-closed contract: a character that is not ready (unlocked / anchor not
ready / not confirmed) raises ``CHARACTER_NOT_READY``, and a confirmed
character that has no accepted ``face45``/``front`` raises
``REFERENCE_SET_INCOMPLETE`` — the resolver never drops a required identity ref
to satisfy a size budget.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.character import Character
from ..models.character_consistency import CharacterView
from ..models.storyboard import Storyboard, storyboard_characters
from .character_guard import GuardError
from .media_artifact import StoryboardNotFound
from .operation_lease import StoryboardTokenChanged

# Character priority is by ``sort_order``; per-character view order is fixed.
_VIEW_ORDER = ("face45", "front", "side", "back")
_REQUIRED_VIEWS = ("face45", "front")
_IDENTITY_VIEWS = ("face45", "front")
_IMAGE_UPLOAD_TYPES = ("image/png", "image/jpeg", "image/webp", "png", "jpeg", "jpg", "webp")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class CharacterNotReady(GuardError):
    code = "CHARACTER_NOT_READY"
    status_code = 409
    retryable = False


class ReferenceSetIncomplete(GuardError):
    code = "REFERENCE_SET_INCOMPLETE"
    status_code = 422
    retryable = False


class ReferencePurposeRequired(GuardError):
    code = "REFERENCE_PURPOSE_REQUIRED"
    status_code = 422
    retryable = False


class ReferenceInvalidType(GuardError):
    code = "REFERENCE_INVALID_TYPE"
    status_code = 422
    retryable = False


class ReferencePayloadTooLarge(GuardError):
    code = "REFERENCE_PAYLOAD_TOO_LARGE"
    status_code = 422
    retryable = False


@dataclass
class ResolvedRefs:
    refs: list[dict]
    refs_hash: str
    sheet_states_snapshot: dict
    storyboard_token_at_snapshot: int

    @property
    def required_refs(self) -> list[dict]:
        return [r for r in self.refs if r["purpose"] == "identity"]


def _refs_hash(refs: list[dict]) -> str:
    payload = sorted(
        (str(r.get("character_id")), str(r.get("view_id")), str(r.get("ref_asset_sha256")))
        for r in refs
        if r.get("purpose") == "identity"
    )
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


async def _cast(session: AsyncSession, storyboard_id: int) -> list[Character]:
    rows = (
        await session.execute(
            select(Character)
            .join(storyboard_characters, storyboard_characters.c.character_id == Character.id)
            .where(storyboard_characters.c.storyboard_id == storyboard_id)
            .order_by(Character.sort_order, Character.id)
        )
    ).scalars().all()
    return list(rows)


def _character_ready(character: Character) -> bool:
    return (
        character.sheet_phase == "confirmed"
        and character.sheet_locked_at is not None
        and character.face_anchor_status == "ready"
    )


async def resolve_shot_references(
    session: AsyncSession, storyboard_id: int, shot_token: int
) -> ResolvedRefs:
    """Resolve the ordered, immutable reference set for a storyboard's cast.

    ``shot_token`` is the caller's snapshotted ``media_generation_token``; a
    mismatch means a concurrent unlock/force rewrote the storyboard and we abort
    with :class:`StoryboardTokenChanged` (CAS).
    """
    sb = await session.get(Storyboard, storyboard_id)
    if sb is None:
        raise StoryboardNotFound(
            f"storyboard {storyboard_id} not found", details={"storyboard_id": storyboard_id}
        )
    if sb.media_generation_token != shot_token:
        raise StoryboardTokenChanged(
            "storyboard media generation token changed before resolve",
            details={
                "storyboard_id": storyboard_id,
                "expected_token": shot_token,
                "current_token": sb.media_generation_token,
            },
        )

    cast = await _cast(session, storyboard_id)
    refs: list[dict] = []
    snapshot: dict = {}
    for character in cast:
        snapshot[character.id] = {
            "sheet_phase": character.sheet_phase,
            "sheet_revision": character.sheet_revision,
            "sheet_row_version": character.sheet_row_version,
        }
        if not _character_ready(character):
            raise CharacterNotReady(
                f"character {character.id} sheet is not ready",
                details={
                    "character_id": character.id,
                    "sheet_phase": character.sheet_phase,
                    "sheet_locked_at": character.sheet_locked_at is not None,
                    "face_anchor_status": character.face_anchor_status,
                },
            )

        views = (
            await session.execute(
                select(CharacterView).where(
                    CharacterView.character_id == character.id,
                    CharacterView.sheet_revision == character.sheet_revision,
                    CharacterView.state == "accepted",
                )
            )
        ).scalars().all()
        by_type = {v.view_type: v for v in views}

        if not any(vt in by_type for vt in _REQUIRED_VIEWS):
            raise ReferenceSetIncomplete(
                f"character {character.id} has no accepted face45/front",
                details={"character_id": character.id, "sheet_revision": character.sheet_revision},
            )

        for view_type in _VIEW_ORDER:
            view = by_type.get(view_type)
            if view is None:
                continue
            refs.append(
                {
                    "character_id": character.id,
                    "name": character.name or "",
                    "appearance": character.appearance or "",
                    "costume": character.costume or "",
                    "hairstyle": character.hairstyle or "",
                    "accessories": character.accessories or "",
                    "view_id": view.id,
                    "ref_id": view.id,
                    "ref_kind": "sheet_view",
                    "purpose": "identity" if view_type in _IDENTITY_VIEWS else "optional",
                    "view_type": view_type,
                    "ref_sheet_revision": character.sheet_revision,
                    "ref_asset_sha256": view.asset_sha256,
                    "url": view.url,
                }
            )

    return ResolvedRefs(
        refs=refs,
        refs_hash=_refs_hash(refs),
        sheet_states_snapshot=snapshot,
        storyboard_token_at_snapshot=shot_token,
    )


# --------------------------------------------------------------------------- #
# Uploaded reference policy (§3.6.5-6)
# --------------------------------------------------------------------------- #
def validate_uploaded_reference(
    upload: dict,
    *,
    purpose: Optional[str],
    profile=None,
) -> dict:
    """Validate an uploaded reference and normalise it into a ref dict.

    * ``purpose`` is mandatory (identity-critical vs optional) — a missing
      purpose fails closed with :class:`ReferencePurposeRequired`.
    * only image mime/types may be consumed; a ``pdf`` masquerading as an image
      raises :class:`ReferenceInvalidType`.
    * a single item larger than the verified profile ``Y`` (or total ``X``)
      raises :class:`ReferencePayloadTooLarge`.
    """
    if not purpose:
        raise ReferencePurposeRequired(
            "uploaded reference requires an explicit purpose",
            details={"upload_id": upload.get("id")},
        )
    content_type = str(upload.get("content_type") or upload.get("kind") or "").lower()
    if content_type not in _IMAGE_UPLOAD_TYPES:
        raise ReferenceInvalidType(
            f"uploaded reference type {content_type!r} is not an image",
            details={"upload_id": upload.get("id"), "content_type": content_type},
        )
    size = int(upload.get("size_bytes") or 0)
    if profile is not None:
        y = int(getattr(profile, "max_single_wire_bytes", 0) or 0)
        x = int(getattr(profile, "max_request_body_bytes", 0) or 0)
        if y and size > y:
            raise ReferencePayloadTooLarge(
                f"uploaded reference {size}B exceeds profile Y={y}",
                details={"upload_id": upload.get("id"), "size_bytes": size, "max_single_wire_bytes": y},
            )
        if x and size > x:
            raise ReferencePayloadTooLarge(
                f"uploaded reference {size}B exceeds profile X={x}",
                details={"upload_id": upload.get("id"), "size_bytes": size, "max_request_body_bytes": x},
            )
    return {
        "character_id": upload.get("character_id"),
        "ref_upload_id": upload.get("id"),
        "ref_kind": "upload",
        "ref_asset_sha256": upload["sha256"],
        "purpose": purpose,
        "disposition": "kept",
    }


__all__ = [
    "ResolvedRefs",
    "CharacterNotReady",
    "ReferenceSetIncomplete",
    "ReferencePurposeRequired",
    "ReferenceInvalidType",
    "ReferencePayloadTooLarge",
    "resolve_shot_references",
    "validate_uploaded_reference",
]
