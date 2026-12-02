"""The single first-frame media entry point (P0-C Batch 6, §2.2 / §3.4-3.7).

``ensure_shot_first_frame`` is the *only* public way to produce a storyboard's
first frame. It replaces the old text-to-image call in ``video.py`` (which never
passed reference images — the "首帧换脸" bug) with a strict three-stage flow:

  段1 snapshot (DB txn)  acquire the storyboard operation lease (CAS on
      ``media_generation_token``), resolve the confirmed-cast references, occupy
      the sorted character-ref leases, open a generation attempt, and snapshot
      every character's sheet state. Committed so a concurrent caller for the
      same generation observes the lease (dual-lock dedup).

  段2 provider (NO DB txn)  compile the prompt through the compiler facade, plan
      the exact wire payload from the *verified* capability profile
      (X/Y/Z only from the profile), and call the provider WITH the resolved
      reference images. No session/transaction is held across the ``await``.

  段3 finalize (DB txn)  localize + hash the asset, record a provisional
      artifact, re-resolve to detect any reference/token change (CAS →
      REFERENCE_REVISION_CHANGED / STORYBOARD_TOKEN_CHANGED), finalize the
      current pointer, require-current, close the attempt and release leases.

Fail-closed: on any failure the current pointer is never written, the sheet
snapshot is restored, the attempt is closed, and the leases are released. A
provider round-trip that lost the token/reference race becomes non-current
history, never a silent success.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
from io import BytesIO
import mimetypes
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import STORAGE_DIR
from ..models.character import Character
from ..models.storyboard import Storyboard
from . import generation_attempt as attempts
from . import media_artifact
from . import operation_lease as leases
from . import prompt_compiler
from .first_frame_qc import (
    FirstFrameQCFailed,
    FirstFrameQCResult,
    MAX_QC_RETRIES,
    evaluate_first_frame_qc,
)
from .media_artifact import RefsHashConflict, StoryboardNotFound
from .media_payload import plan_media_payload
from .operation_lease import StoryboardTokenChanged
from .shot_resolver import ResolvedRefs, resolve_shot_references

_OP = "first_frame"
_DEFAULT_SIZE = "768x1344"
_IDENTITY_ONLY_REF = (
    "Reference images are IDENTITY ONLY. Ignore any studio gray/white backdrop "
    "in the references. Render only the scene described below "
    "(used-car showroom / described location)."
)


@dataclass
class FirstFrameResult:
    artifact_id: str
    url: str
    generation_token: int
    refs_hash: str
    kept_refs: int
    dropped_refs: int


@dataclass
class ProviderReferenceBundle:
    values: list[str]
    selected_refs: list[dict]
    position_groups: list[tuple[int, ...]]
    used_board: bool
    intentionally_omitted: dict[int, str]


class ReferenceBoardRequired(RuntimeError):
    code = "REFERENCE_BOARD_REQUIRED"


def _default_localize(url: str) -> str:
    return url


def _default_hash(url: str) -> str:
    return hashlib.sha256((url or "").encode("utf-8")).hexdigest()


def _local_storage_reference_path(url: str):
    if not url or not url.startswith("/storage/"):
        return None
    root = STORAGE_DIR.resolve()
    path = (root / url.removeprefix("/storage/")).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path


def _provider_reference_value(url: str, profile) -> str:
    """Turn a locally stored reference image into remote-provider input bytes.

    `/storage/...` is only meaningful to DramaForge's own server. A remote image
    provider cannot fetch it, so use a compact JPEG data URI when the verified
    capability profile explicitly permits data URIs. Remote URLs and existing
    data URIs remain byte-for-byte unchanged.
    """
    if not url or url.startswith(("http://", "https://", "data:image/")):
        return url
    if not url.startswith("/storage/") or not getattr(profile, "accepts_data_uri", False):
        return url

    path = _local_storage_reference_path(url)
    if path is None:
        return url

    raw = path.read_bytes()
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    try:
        from PIL import Image

        image = Image.open(BytesIO(raw)).convert("RGB")
        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
        image.thumbnail((448, 768), resampling)
        encoded = BytesIO()
        image.save(encoded, format="JPEG", quality=78, optimize=True)
        raw = encoded.getvalue()
        mime = "image/jpeg"
    except Exception:
        # The exact original bytes are still preferable to a provider-unreadable
        # local path; profile limits are enforced immediately after this step.
        pass
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _cast_board_data_uri(urls: list[str], profile) -> str | None:
    """Compose local cast portraits into one provider-visible reference board.

    Uses a flat mid-gray panel (not the studio seamless look) and a thin separator
    so the board itself is less likely to leak into the generated scene backdrop.
    """
    if len(urls) < 2 or not getattr(profile, "accepts_data_uri", False):
        return None
    paths = [_local_storage_reference_path(url) for url in urls]
    if any(path is None for path in paths):
        return None

    try:
        from PIL import Image, ImageDraw

        cell_width, cell_height = 448, 768
        gap = 8
        board_w = cell_width * len(paths) + gap * (len(paths) - 1)
        board = Image.new("RGB", (board_w, cell_height), (96, 96, 96))
        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
        draw = ImageDraw.Draw(board)
        for index, path in enumerate(paths):
            with Image.open(path) as source:
                portrait = source.convert("RGB")
            portrait.thumbnail((cell_width - 16, cell_height - 16), resampling)
            x0 = index * (cell_width + gap)
            # Cut a simple subject plate: dim the brightest studio backdrop a bit
            # by pasting onto mid-gray rather than white.
            x = x0 + (cell_width - portrait.width) // 2
            y = (cell_height - portrait.height) // 2
            board.paste(portrait, (x, y))
            if index > 0:
                line_x = x0 - gap // 2
                draw.line([(line_x, 0), (line_x, cell_height)], fill=(60, 60, 60), width=2)

        encoded = BytesIO()
        board.save(encoded, format="JPEG", quality=82, optimize=True)
        return f"data:image/jpeg;base64,{base64.b64encode(encoded.getvalue()).decode('ascii')}"
    except Exception:
        return None


def _shot_ctx(
    sb: Storyboard,
    *,
    cast_size: int = 0,
    cast_board: bool = False,
    qc_suffix: str = "",
) -> dict:
    parts: list[str] = [_IDENTITY_ONLY_REF]
    if cast_size >= 2:
        parts.append(
            "The single cast-board reference contains the complete cast from left to right. "
            "Render every person on that board exactly once; do not add or duplicate people."
            if cast_board
            else "Each supplied identity image represents one distinct cast member. "
            "Render each cast member once only; do not duplicate a character from alternate views."
        )
    elif cast_size == 1:
        parts.append(
            "Single cast member only. Do not invent a second person or clone. "
            "NOT a character turnaround, sheet, or multi-view contact strip — "
            "one cinematic pose in the described scene only."
        )
    else:
        parts.append(
            "No cast members in frame — focus on the prop/detail described. "
            "Do not invent people."
        )
    if qc_suffix:
        parts.append(qc_suffix)
    return {
        "scene": sb.description,
        "action": sb.action,
        "shot_type": sb.shot_type,
        "camera": sb.movement,
        "frame_content": " ".join(parts),
    }


async def _load_cast_embeddings(
    session: AsyncSession, character_ids: list[int]
) -> list:
    """Load one ready embedding vector per character (prefer face45, then front)."""
    if not character_ids:
        return []
    import numpy as np
    from sqlalchemy import select

    from ..models.character_consistency import CharacterFaceEmbedding, CharacterView
    from .face_consistency.extract import ACTIVE_MODEL

    vectors = []
    for character_id in character_ids:
        rows = list(
            (
                await session.execute(
                    select(CharacterFaceEmbedding).where(
                        CharacterFaceEmbedding.character_id == character_id,
                        CharacterFaceEmbedding.status == "ready",
                        CharacterFaceEmbedding.model == ACTIVE_MODEL,
                        CharacterFaceEmbedding.embedding.isnot(None),
                    )
                )
            ).scalars().all()
        )
        if not rows:
            continue
        # Prefer face45 source when we can resolve view_type.
        preferred = None
        for row in rows:
            if not row.source_view_id:
                continue
            view = await session.get(CharacterView, row.source_view_id)
            if view and view.view_type == "face45":
                preferred = row
                break
        chosen = preferred or rows[0]
        vectors.append(
            np.frombuffer(chosen.embedding, dtype="<f4").copy()
        )
    return vectors


def _resolve_local_qc_path(url: str):
    path = _local_storage_reference_path(url)
    return path


def _provider_reference_selection(
    resolved: ResolvedRefs,
) -> tuple[list[tuple[int, dict]], dict[int, str]]:
    """Select one primary identity view per cast member.

    The resolver orders each character's views as ``face45``, then ``front``.
    Sending both angles for a single-character shot makes some image models
    emit a character turnaround sheet instead of a cinematic close-up — so
    every shot (1-cast or multi-cast) keeps only the first identity view per
    character.
    """
    selected: list[tuple[int, dict]] = []
    selected_character_ids: set[int] = set()
    for position, ref in enumerate(resolved.refs):
        character_id = ref["character_id"]
        if ref.get("purpose") != "identity" or character_id in selected_character_ids:
            continue
        selected.append((position, ref))
        selected_character_ids.add(character_id)

    selected_positions = {position for position, _ in selected}
    omitted = {
        position: "secondary_identity_view"
        for position in range(len(resolved.refs))
        if position not in selected_positions
    }
    return selected, omitted


def prepare_provider_reference_bundle(
    resolved: ResolvedRefs,
    profile,
    localize: Callable[[str], str],
    *,
    continuity_url: str | None = None,
    require_board: bool = False,
    continuity_only: bool = False,
) -> ProviderReferenceBundle:
    selected, omitted = _provider_reference_selection(resolved)
    if continuity_only:
        if not continuity_url:
            raise ReferenceBoardRequired("approved start frame is required")
        value = _provider_reference_value(localize(continuity_url), profile)
        if not value or value.startswith("/storage/"):
            raise ReferenceBoardRequired(
                "approved start frame is not provider-visible"
            )
        return ProviderReferenceBundle(
            values=[value],
            selected_refs=[ref for _, ref in selected],
            position_groups=[],
            used_board=False,
            intentionally_omitted=omitted,
        )

    board_urls = ([localize(continuity_url)] if continuity_url else []) + [
        localize(ref["url"]) for _, ref in selected
    ]
    use_board = bool(continuity_url) or len(
        {ref["character_id"] for _, ref in selected}
    ) >= 2
    board = (
        _cast_board_data_uri(board_urls, profile)
        if use_board and len(board_urls) >= 2
        else None
    )
    if board:
        values = [board]
        groups = [tuple(position for position, _ in selected)]
    elif require_board:
        raise ReferenceBoardRequired("canonical reference board could not be built")
    else:
        values = [
            _provider_reference_value(localize(ref["url"]), profile)
            for _, ref in selected
        ]
        groups = [(position,) for position, _ in selected]
    return ProviderReferenceBundle(
        values=values,
        selected_refs=[ref for _, ref in selected],
        position_groups=groups,
        used_board=bool(board),
        intentionally_omitted=omitted,
    )


def _media_refs(
    resolved: ResolvedRefs,
    kept_positions: set[int],
    omitted_reasons: dict[int, str] | None = None,
) -> list[dict]:
    """Convert resolver refs into provenance ref dicts (kept/dropped by plan)."""
    omitted_reasons = omitted_reasons or {}
    out: list[dict] = []
    for position, ref in enumerate(resolved.refs):
        kept = position in kept_positions
        out.append(
            {
                "character_id": ref["character_id"],
                "ref_sheet_revision": ref.get("ref_sheet_revision"),
                "ref_sheet_view_id": ref.get("view_id"),
                "ref_kind": "sheet_view",
                "ref_asset_sha256": ref["ref_asset_sha256"],
                "disposition": "kept" if kept else "dropped",
                "drop_reason": None if kept else omitted_reasons.get(position, "planner_dropped"),
                "position": position,
            }
        )
    return out


def _ref_lease_keys(resolved: ResolvedRefs, storyboard_id: int, token: int) -> list[str]:
    keys: set[str] = set()
    for ref in resolved.refs:
        if ref.get("purpose") != "identity":
            continue
        keys.add(
            leases.character_ref_operation_key(
                ref["character_id"], ref["ref_sheet_revision"], storyboard_id, token, _OP
            )
        )
    return sorted(keys)


async def _restore_sheet_states(session: AsyncSession, snapshot: dict) -> None:
    """Defensive rollback: write each character's sheet state back to snapshot."""
    for character_id, state in snapshot.items():
        await session.execute(
            update(Character)
            .where(Character.id == character_id)
            .values(
                sheet_phase=state["sheet_phase"],
                sheet_revision=state["sheet_revision"],
                sheet_row_version=state["sheet_row_version"],
            )
        )


async def ensure_shot_first_frame(
    session: AsyncSession,
    storyboard_id: int,
    *,
    image_provider,
    profile,
    force: bool = False,
    generator: str = "dramaforge:image",
    size: str = _DEFAULT_SIZE,
    localize: Callable[[str], str] = _default_localize,
    hash_asset: Callable[[str], str] = _default_hash,
    style: str = "short_drama",
) -> FirstFrameResult:
    """Produce (or reuse) the storyboard's first frame through the full gate.

    ``profile`` MUST be a verified :class:`ProviderCapabilityProfile`; X/Y/Z are
    read only from it. Raises the structured guard errors (409/422/503) rather
    than ever falling back to a legacy URL as a success signal.
    """
    holder_id = f"first_frame:{uuid.uuid4().hex}"

    # ----------------------------- 段1 snapshot ----------------------------- #
    sb = await session.get(Storyboard, storyboard_id)
    if sb is None:
        raise StoryboardNotFound(
            f"storyboard {storyboard_id} not found", details={"storyboard_id": storyboard_id}
        )
    token = sb.media_generation_token

    # Reuse a fresh current artifact unless the caller forces regeneration.
    if not force:
        existing = await media_artifact.get_current_artifact(
            session, "first_frame", storyboard_id=storyboard_id
        )
        if existing is not None and not existing.is_stale and existing.generation_token == token:
            repaired = False
            if not sb.first_frame_image and existing.url:
                sb.first_frame_image = existing.url
                repaired = True
            if sb.first_frame_artifact_id != existing.artifact_id:
                sb.first_frame_artifact_id = existing.artifact_id
                repaired = True
            if repaired:
                await session.commit()
            return FirstFrameResult(
                artifact_id=existing.artifact_id,
                url=existing.url or "",
                generation_token=token,
                refs_hash=(existing.metadata_json or {}).get("refs_hash", ""),
                kept_refs=(existing.metadata_json or {}).get("refs_count", 0),
                dropped_refs=0,
            )

    storyboard_lease = await leases.acquire_storyboard_lease(
        session, storyboard_id, _OP, token, holder_id
    )
    resolved = await resolve_shot_references(session, storyboard_id, token)
    ref_keys = _ref_lease_keys(resolved, storyboard_id, token)
    ref_leases: list[leases.Lease] = []
    if ref_keys:
        ref_leases = await leases.acquire_character_ref_leases(
            session, ref_keys, _OP, holder_id
        )
    attempt = await attempts.start_attempt(
        session, storyboard_lease.operation_key, resolved.refs_hash
    )
    attempt_id = attempt.id
    snapshot = resolved.sheet_states_snapshot
    await session.commit()

    # ----------------------------- 段2 provider ----------------------------- #
    # NO DB transaction is held across the provider round-trip.
    async def _fail(error_code: str, *, recoverable: bool, restore: bool) -> None:
        # A flush/commit error leaves SQLAlchemy in PendingRollback.  Clear the
        # failed transaction first, then close the already-committed attempt
        # and leases in a fresh transaction.
        await session.rollback()
        if restore:
            await _restore_sheet_states(session, snapshot)
        await attempts.mark_failed(
            session, attempt_id, error_code=error_code, recoverable=recoverable
        )
        await leases.release_leases(session, holder_id)
        await session.commit()

    try:
        cast_size = len({ref["character_id"] for ref in resolved.refs})
        cast_character_ids = sorted(
            {int(ref["character_id"]) for ref in resolved.refs if ref.get("character_id") is not None}
        )
        cast_embeddings = await _load_cast_embeddings(session, cast_character_ids)
        bundle = prepare_provider_reference_bundle(
            resolved,
            profile,
            localize,
            require_board=cast_size >= 2,
        )
        selected_cast_size = len({ref["character_id"] for ref in bundle.selected_refs})
        required_positions = {
            position
            for position_group, ref in zip(bundle.position_groups, bundle.selected_refs)
            for position in position_group
            if ref.get("purpose") == "identity"
        }
        plan_refs = [
            {
                "value": value,
                "kind": "data_uri" if value.startswith("data:") else "url",
                "required": any(position in required_positions for position in position_group),
            }
            for value, position_group in zip(bundle.values, bundle.position_groups)
        ]
    except Exception as exc:  # planning / profile / compiler error — nothing sent
        await _fail(getattr(exc, "code", "PLAN_FAILED"), recoverable=False, restore=True)
        raise

    qc_suffix = ""
    qc_result: FirstFrameQCResult | None = None
    compiled = None
    prepared = None
    local_url = ""
    asset_sha = ""
    provider_rounds = 0

    for qc_round in range(MAX_QC_RETRIES + 1):
        try:
            compiled = prompt_compiler.compile_shot_prompt(
                _shot_ctx(
                    sb,
                    cast_size=selected_cast_size,
                    cast_board=bundle.used_board,
                    qc_suffix=qc_suffix,
                ),
                bundle.selected_refs,
                None,
                style,
            )

            def _build_payload(reference_values: list[str], _compiled=compiled) -> dict:
                return {
                    "prompt": _compiled.prompt,
                    "size": size,
                    "n": 1,
                    "reference_images": reference_values,
                }

            prepared = plan_media_payload(
                profile, prompt=compiled.prompt, refs=plan_refs, build_payload=_build_payload
            )
        except Exception as exc:
            await _fail(getattr(exc, "code", "PLAN_FAILED"), recoverable=False, restore=True)
            raise

        if qc_round == 0:
            try:
                await attempts.mark_submitted(
                    session,
                    attempt_id,
                    request_sha256=prepared.request_sha256,
                    wire_bytes=prepared.total_wire_bytes,
                )
                await session.commit()
            except Exception:
                await _fail("ATTEMPT_SUBMISSION_FAILED", recoverable=True, restore=True)
                raise

        try:
            urls = await image_provider.generate_image(
                prompt=compiled.prompt,
                size=size,
                n=1,
                reference_images=prepared.reference_values or None,
            )
            provider_rounds += 1
        except asyncio.CancelledError:
            await _fail("PROVIDER_CANCELLED", recoverable=True, restore=True)
            raise
        except Exception as exc:
            await _fail(getattr(exc, "code", "PROVIDER_ERROR"), recoverable=True, restore=True)
            raise
        if not urls:
            await _fail("PROVIDER_EMPTY", recoverable=True, restore=True)
            raise media_artifact.ArtifactStale(
                "provider returned no first-frame image",
                details={"storyboard_id": storyboard_id},
            )

        try:
            for lease in [storyboard_lease, *ref_leases]:
                await leases.assert_lease(session, lease)
        except (leases.LeaseLost, leases.LeaseRevoked) as exc:
            await _fail(getattr(exc, "code", "LEASE_REVOKED"), recoverable=True, restore=False)
            raise

        local_url = localize(urls[0])
        qc_path = _resolve_local_qc_path(local_url)
        if qc_path is not None:
            qc_result = evaluate_first_frame_qc(
                qc_path,
                expected_face_count=selected_cast_size,
                cast_embeddings=cast_embeddings,
            )
            if qc_result.passed:
                break
            qc_suffix = qc_result.rewritten_prompt_suffix or qc_suffix
            if qc_round >= MAX_QC_RETRIES:
                sb_fail = await session.get(Storyboard, storyboard_id)
                if sb_fail is not None:
                    sb_fail.qc_status = "qc_failed"
                    sb_fail.qc_attempts = provider_rounds
                    await session.commit()
                await _fail("FIRST_FRAME_QC_FAILED", recoverable=True, restore=True)
                raise FirstFrameQCFailed(
                    f"first frame QC failed after {provider_rounds} attempts: "
                    f"{qc_result.failure_summary}",
                    result=qc_result,
                )
            continue
        # Remote/non-local URL: cannot run pixel QC — accept with pending note.
        qc_result = FirstFrameQCResult(
            passed=True,
            flags=[],
            details={"face_tooling": "skipped_non_local"},
        )
        break

    assert compiled is not None and prepared is not None
    asset_sha = hash_asset(local_url)
    kept_positions = {
        position
        for ref in prepared.kept
        for position in bundle.position_groups[ref.position]
    }
    omitted_reasons = dict(bundle.intentionally_omitted)
    for ref in prepared.dropped:
        for position in bundle.position_groups[ref.position]:
            omitted_reasons[position] = ref.drop_reason or "planner_dropped"
    media_refs = _media_refs(resolved, kept_positions, omitted_reasons)
    qc_meta = {
        "passed": bool(qc_result and qc_result.passed),
        "flags": list(qc_result.flags) if qc_result else [],
        "face_count": qc_result.face_count if qc_result else None,
        "min_similarity": qc_result.min_similarity if qc_result else None,
        "provider_rounds": provider_rounds,
        "details": (qc_result.details if qc_result else {}),
    }

    # ----------------------------- 段3 finalize ----------------------------- #
    try:
        art = await media_artifact.record_artifact(
            session,
            kind="first_frame",
            generator=generator,
            refs=media_refs,
            generation_token=token,
            source_op=storyboard_lease.operation_key,
            url=local_url,
            asset_sha256=asset_sha,
            capability_profile_version=prepared.profile_version,
            storyboard_id=storyboard_id,
            metadata={
                "prompt_hash": compiled.hash,
                "compiler_version": compiled.compiler_version,
                "request_sha256": prepared.request_sha256,
                "dropped": prepared.dropped_summary(),
                "qc": qc_meta,
            },
        )
        stored_hash = (art.metadata_json or {})["refs_hash"]
        artifact_id = art.artifact_id
        await attempts.mark_provider_success(
            session,
            attempt_id,
            provider_request_id=None,
            wire_bytes=prepared.total_wire_bytes,
            request_sha256=prepared.request_sha256,
        )
    except asyncio.CancelledError:
        await _fail("FINALIZE_CANCELLED", recoverable=True, restore=True)
        raise
    except Exception:
        await _fail("PERSISTENCE_FAILED", recoverable=True, restore=True)
        raise

    # CAS: re-resolve; a changed token / reference set fences this late result as
    # non-current history (the provisional row is intentionally kept). Expire
    # cached state so the re-select reads current DB rows, while keeping caller-
    # owned ORM objects attached for batch localization / last-frame writes.
    session.expire_all()
    try:
        reresolved = await resolve_shot_references(session, storyboard_id, token)
    except StoryboardTokenChanged:
        await attempts.mark_failed(
            session, attempt_id, error_code="STORYBOARD_TOKEN_CHANGED", recoverable=True
        )
        await leases.release_leases(session, holder_id)
        await session.commit()
        raise
    if reresolved.refs_hash != resolved.refs_hash:
        await attempts.mark_failed(
            session, attempt_id, error_code="REFERENCE_REVISION_CHANGED", recoverable=True
        )
        await leases.release_leases(session, holder_id)
        await session.commit()
        raise RefsHashConflict(
            "reference set changed between snapshot and finalize",
            details={
                "artifact_id": artifact_id,
                "snapshot_refs_hash": resolved.refs_hash,
                "current_refs_hash": reresolved.refs_hash,
            },
        )

    try:
        await media_artifact.finalize_artifact(
            session, artifact_id, generation_token=token, expected_refs_hash=stored_hash
        )
        current = await media_artifact.require_current_artifact(
            session, "first_frame", storyboard_id=storyboard_id, expected_token=token
        )

        sb = await session.get(Storyboard, storyboard_id)
        sb.first_frame_image = local_url
        sb.first_frame_artifact_id = current.artifact_id
        sb.qc_status = "qc_passed"
        sb.qc_attempts = provider_rounds
        await attempts.mark_finalized(session, attempt_id)
        await leases.release_leases(session, holder_id)
        await session.commit()
    except asyncio.CancelledError:
        await _fail("FINALIZE_CANCELLED", recoverable=True, restore=True)
        raise
    except Exception:
        await _fail("PERSISTENCE_FAILED", recoverable=True, restore=True)
        raise

    return FirstFrameResult(
        artifact_id=current.artifact_id,
        url=local_url,
        generation_token=token,
        refs_hash=stored_hash,
        kept_refs=len(kept_positions),
        dropped_refs=len(media_refs) - len(kept_positions),
    )


__all__ = [
    "FirstFrameResult",
    "FirstFrameQCFailed",
    "ProviderReferenceBundle",
    "ReferenceBoardRequired",
    "ensure_shot_first_frame",
    "prepare_provider_reference_bundle",
]
