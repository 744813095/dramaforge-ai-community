"""In-process worker for character sheet_views / sheet_view_redraw tasks.

P0-B enqueues durable ``tasks`` + ``task_leases`` rows and sets
``sheet_phase=queued``. This module claims those leases, generates front then
derived views, writes provenance + ``CharacterView`` candidates, and advances
the package to ``pending_confirm`` (or ``failed``).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ai.manager import AIManager
from ..database import get_session_factory
from ..models.character import Character
from ..models.character_consistency import (
    CharacterView,
    ProviderCapabilityProfile,
    TaskLease,
)
from ..models.task import AIConfig, Task
from . import character_guard as guard
from .media.image_reference import storage_image_reference
from .character_sheet import DERIVED_VIEW_TYPES, VIEW_TYPES, _op_key
from .face_consistency.presence import (
    FACE_GATED_VIEW_TYPES,
    FACE_PRESENCE_ACTIVE_STATES,
    apply_face_presence_status,
    resolve_view_face_presence,
)
from .operation_lease import Lease, LeaseLost, LeaseRevoked, assert_lease

logger = logging.getLogger(__name__)

_SHEET_TASK_TYPES = ("sheet_views", "sheet_view_redraw")
_LEASE_TTL = timedelta(minutes=30)
_POLL_IDLE_SEC = 2.0
_POLL_BUSY_SEC = 0.2

_VIEW_HINTS = {
    "front": (
        "正面全身定妆参考图，人物正对镜头自然站立，头到脚完整入镜，"
        "双肩平行于镜头，两只眼睛都清晰可见，服装与鞋子清楚，浅灰纯色背景。"
    ),
    "side": (
        "严格正侧面全身定妆参考图，orthographic side profile, camera yaw exactly 90 degrees。"
        "人物朝向画面左侧，头到脚完整入镜，全身站立，禁止半身/特写。"
        "只能看见一侧脸轮廓：一只眼睛、一侧耳朵、鼻梁剪影；另一侧脸完全不可见。"
        "双肩呈前后纵深，禁止四分之三侧面，禁止 30/45/60 度，禁止两只眼睛同时可见，"
        "浅灰纯色背景。"
    ),
    "back": (
        "背面全身定妆参考图，人物完全背对镜头站立，后脑勺朝向镜头，"
        "看不见正面五官，只见后背、后脑与全身轮廓，头到脚完整入镜，浅灰纯色背景。"
    ),
    "face45": (
        "45 度半侧面面部锚点近景，胸部以上特写，不是全身远景。"
        "面部转向约 45 度，两只眼睛都可见但朝向斜侧，肩部以上占画面主体，"
        "禁止全身入镜，禁止严格正侧面，浅灰纯色背景。"
    ),
}

# Base portrait prompt always forces front full-body framing; non-front views
# rebuild composition separately and only reuse the identity/clothing clause.


def _appearance_only_prompt(char: Character) -> str:
    """Reuse portrait appearance text but drop front/full-body framing locks."""
    from ..api.characters import _build_image_prompt

    base = _build_image_prompt(char)
    # Keep identity/clothing sentences; drop the universal front full-body boilerplate
    # by rebuilding from the trailing identity clause when possible.
    marker = "中国"
    idx = base.find(marker)
    if idx >= 0:
        identity = base[idx:]
    else:
        identity = base
    return identity


def _clothing_lock_clause(char: Character) -> str:
    """Hard clothing lock so derived views do not drift into denim/different outfits."""
    costume = (char.costume or "").strip()
    appearance = (char.appearance or "").strip()
    clothing = costume or appearance or "与正面定妆图完全相同的服装"
    return (
        f"服装锁定（最高优先级）：必须与正面定妆图完全同一套衣服与配饰（{clothing}）。"
        "保持与正面定妆相同的颜色、面料、下摆扎法与鞋履。"
        "禁止换色、换面料、换款式；禁止把衬衫改为未扎进裤子（若正面为扎入）；"
        "禁止把皮鞋改成帆布鞋或运动鞋；禁止增加胸袋或外套（除非正面定妆已有）。"
        "same exact outfit as the front reference plate, identical color and fabric."
    )


def _view_prompt(char: Character, view_type: str, *, used_refs: bool = False) -> str:
    identity = _appearance_only_prompt(char)
    hint = _VIEW_HINTS.get(view_type, "")
    if view_type == "front":
        framing = (
            "竖版9:16真人全身角色定妆参考图，服装电商式全身模特图，"
            "full body shot, head-to-toe，单人居中。"
        )
        lock = ""
    elif view_type == "face45":
        framing = (
            "竖版9:16真人近景定妆参考图，medium close-up, chest-up only，"
            "不是全身，头部与上半身占画面主体。"
        )
        lock = _clothing_lock_clause(char)
    else:
        framing = (
            "竖版9:16真人全身角色定妆参考图，full body shot, head-to-toe，单人居中。"
        )
        lock = _clothing_lock_clause(char)
    if used_refs:
        # Agnes img2img follows edit instructions better than a fresh casting brief.
        edit = (
            "这是图生图编辑任务：必须以参考图中的同一人物与同一套服装为唯一真相。"
            "只改变拍摄机位/朝向，禁止重画成另一套衣服。"
            "Preserve exact outfit from the reference image: same shirt color/fabric/tuck, "
            "same pants, same shoes; no new pocket, no sneakers, no recolor."
        )
        if view_type == "side":
            edit += (
                " Camera move only: rotate subject yaw to exact left-facing 90-degree side profile. "
                "Keep full body head-to-toe. Do not keep a three-quarter / 45-degree pose."
            )
        elif view_type == "face45":
            edit += (
                " Camera move only: crop to chest-up medium close-up and turn face about 45 degrees. "
                "Not a full-body shot."
            )
        return f"{edit} {framing}{hint} {lock} 同一角色身份：{identity}".strip()
    return f"{framing}{hint} {lock} 同一角色身份：{identity}".strip()

_worker_task: Optional[asyncio.Task] = None
_stop = False
_wake = asyncio.Event()
_running_jobs: set[int] = set()


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #
def start_sheet_views_worker() -> None:
    global _worker_task, _stop
    if _worker_task and not _worker_task.done():
        return
    _stop = False
    _wake.set()
    _worker_task = asyncio.create_task(_poll_loop(), name="sheet-views-worker")
    logger.info("sheet_views worker started")


async def stop_sheet_views_worker() -> None:
    global _stop, _worker_task
    _stop = True
    _wake.set()
    if _worker_task and not _worker_task.done():
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
    _worker_task = None


def kick_sheet_views_worker() -> None:
    """Wake the poller after a new enqueue (no-op if worker not started)."""
    _wake.set()


async def _poll_loop() -> None:
    while not _stop:
        try:
            worked = await process_next_pending_task()
        except Exception:
            logger.exception("sheet_views poller tick failed")
            worked = False
        if worked:
            await asyncio.sleep(_POLL_BUSY_SEC)
            continue
        try:
            await asyncio.wait_for(_wake.wait(), timeout=_POLL_IDLE_SEC)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


# --------------------------------------------------------------------------- #
# Claim + run
# --------------------------------------------------------------------------- #
async def process_next_pending_task() -> bool:
    """Claim and run one pending sheet task. Returns True if work was done."""
    factory = get_session_factory()
    task_id: Optional[int] = None
    async with factory() as db:
        task = (
            await db.execute(
                select(Task)
                .where(
                    Task.task_type.in_(_SHEET_TASK_TYPES),
                    Task.status == "pending",
                )
                .order_by(Task.id.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if task is None:
            return await process_next_unchecked_face_presence()
        if task.id in _running_jobs:
            return False
        task_id = task.id
        _running_jobs.add(task_id)

    try:
        await run_sheet_views_task(task_id)
    finally:
        _running_jobs.discard(task_id)
    return True


async def process_next_unchecked_face_presence() -> bool:
    """Backfill one face-gated view still stuck at ``unchecked`` (accept/lock gate)."""
    factory = get_session_factory()
    async with factory() as db:
        view = (
            await db.execute(
                select(CharacterView)
                .where(
                    CharacterView.view_type.in_(FACE_GATED_VIEW_TYPES),
                    CharacterView.face_presence_status == "unchecked",
                    CharacterView.state.in_(FACE_PRESENCE_ACTIVE_STATES),
                )
                .order_by(CharacterView.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if view is None:
            return False
        before = view.face_presence_status
        status = apply_face_presence_status(view)
        await db.commit()
        logger.info(
            "face presence backfill view=%s type=%s %s→%s",
            view.id,
            view.view_type,
            before,
            status,
        )
        return True


async def run_sheet_views_task(task_id: int) -> None:
    """Execute a single sheet_views / sheet_view_redraw task end-to-end."""
    factory = get_session_factory()
    worker_id = f"sheet-worker:{uuid.uuid4().hex[:10]}"

    async with factory() as db:
        task = await db.get(Task, task_id)
        if task is None or task.status not in {"pending", "leased", "processing"}:
            return
        payload = dict(task.payload or {})
        character_id = int(payload["character_id"])
        sheet_revision = int(payload["sheet_revision"])
        expected_row = int(payload.get("sheet_row_version") or 0)
        if task.task_type == "sheet_view_redraw":
            single = payload.get("view_type")
            view_types = (
                [str(single)]
                if single
                else list(payload.get("view_types") or [])
            )
            if not view_types:
                await _fail_task(db, task, "redraw payload missing view_type")
                await db.commit()
                return
        else:
            view_types = list(payload.get("view_types") or VIEW_TYPES)

        char = await db.get(Character, character_id)
        if char is None:
            await _fail_task(db, task, "character not found")
            await db.commit()
            return
        if char.sheet_revision != sheet_revision:
            await _fail_task(db, task, "sheet revision changed before worker start")
            await db.commit()
            return

        leases = await _claim_task_leases(db, task, worker_id)
        if not leases:
            # Another worker already claimed, or no leases — bail quietly.
            await db.commit()
            return

        profile = await _ensure_image_capability_profile(db)
        task.capability_profile_version = profile.version
        task.status = "processing"
        task.started_at = task.started_at or datetime.utcnow()
        task.checkpoint = {"done_views": [], "worker_id": worker_id}
        await db.flush()

        if char.sheet_phase in {"queued", "failed", "none"}:
            try:
                await guard.cas_update_character_sheet(
                    db,
                    character_id,
                    expected_row,
                    sheet_phase="generating",
                )
                expected_row += 1
            except guard.RowVersionConflict:
                # Parent already moved; keep going if still writable for this rev.
                await db.refresh(char)
                expected_row = char.sheet_row_version

        await db.commit()

    # Provider call outside the claim transaction.
    try:
        await _generate_package(
            task_id=task_id,
            worker_id=worker_id,
            character_id=character_id,
            sheet_revision=sheet_revision,
            view_types=view_types,
            profile_version=profile.version,
        )
    except Exception as exc:
        logger.exception("sheet_views task %s failed", task_id)
        async with factory() as db:
            task = await db.get(Task, task_id)
            char = await db.get(Character, character_id)
            if task is not None:
                await _fail_task(db, task, str(exc)[:500])
            if char is not None and char.sheet_revision == sheet_revision:
                try:
                    await guard.cas_update_character_sheet(
                        db,
                        character_id,
                        char.sheet_row_version,
                        sheet_phase="failed",
                    )
                except guard.GuardError:
                    pass
            await _release_task_leases(db, task_id, worker_id, status="failed")
            await db.commit()


async def _generate_package(
    *,
    task_id: int,
    worker_id: str,
    character_id: int,
    sheet_revision: int,
    view_types: list[str],
    profile_version: str,
) -> None:
    factory = get_session_factory()
    ordered = _ordered_view_types(view_types)
    front_view: Optional[CharacterView] = None
    done: list[str] = []

    for view_type in ordered:
        async with factory() as db:
            task = await db.get(Task, task_id)
            char = await db.get(Character, character_id)
            if task is None or char is None:
                raise RuntimeError("task or character disappeared")
            if char.sheet_revision != sheet_revision:
                raise RuntimeError("sheet revision changed mid-run")

            op_key = _op_key(
                character_id,
                sheet_revision,
                view_type,
                "redraw" if task.task_type == "sheet_view_redraw" else "generate",
            )
            lease_row = await db.get(TaskLease, op_key)
            if lease_row is None:
                raise RuntimeError(f"missing lease {op_key}")
            lease = Lease(
                operation_key=op_key,
                worker_id=worker_id,
                lease_epoch=lease_row.lease_epoch,
                lease_token=lease_row.lease_token or "",
                op_id=lease_row.operation,
            )
            await assert_lease(db, lease)

            existing = await _existing_candidate_for_task(
                db, character_id, sheet_revision, view_type, task_id
            )
            if existing is None and task.task_type == "sheet_views":
                # Gap-fill / retry must not redraw views that already have a
                # usable candidate from an earlier task.
                existing = await _usable_view_slot(
                    db, character_id, sheet_revision, view_type
                )
            if existing is not None:
                if view_type == "front":
                    front_view = existing
                done.append(view_type)
                lease_row.status = "released"
                await _update_progress(db, task, done, len(ordered))
                await db.commit()
                continue

            if view_type in DERIVED_VIEW_TYPES and front_view is None:
                front_view = await _latest_front_candidate(
                    db, character_id, sheet_revision
                )
                if front_view is None:
                    raise RuntimeError("front view required before derived views")

            provider = await AIManager(db).get_image_provider()
            # Side/back must keep full-body outfit (shirt+pants+shoes). Prefer
            # reference-guided generation and fail closed rather than invent a
            # new wardrobe via text-only fallback.
            require_refs = view_type in ("side", "back")
            refs = (
                _reference_payload(front_view, view_type=view_type)
                if view_type in DERIVED_VIEW_TYPES
                else None
            )
            if require_refs and not refs:
                raise RuntimeError(
                    f"{view_type} requires front reference image for clothing lock"
                )
            prompt = _view_prompt(char, view_type, used_refs=bool(refs))

        # Provider I/O without holding the DB session.
        urls, used_refs = await _call_image_provider(
            provider,
            prompt,
            refs,
            require_refs=require_refs,
        )
        if not urls:
            raise RuntimeError(f"{view_type} provider returned no image")
        if view_type in DERIVED_VIEW_TYPES and refs and not used_refs:
            logger.warning(
                "sheet view %s generated without provider reference images", view_type
            )

        async with factory() as db:
            task = await db.get(Task, task_id)
            char = await db.get(Character, character_id)
            if task is None or char is None:
                raise RuntimeError("task or character disappeared during finalize")
            await assert_lease(
                db,
                Lease(
                    operation_key=op_key,
                    worker_id=worker_id,
                    lease_epoch=lease.lease_epoch,
                    lease_token=lease.lease_token,
                    op_id=lease.op_id,
                ),
            )

            from ..api.characters import _localize_character_image, _sha256_of_local

            try:
                local_url = _localize_character_image(char, urls[0])
            except Exception:
                local_url = urls[0]
            asset_sha256 = _sha256_of_local(local_url)
            if not asset_sha256:
                # Fail closed for require_media — force a local hashable copy.
                local_url = _force_localize_bytes(char, urls[0], local_url)
                asset_sha256 = _sha256_of_local(local_url)
            if not asset_sha256:
                raise RuntimeError(f"{view_type} asset hash unavailable after localize")

            artifact_id = uuid.uuid4().hex
            ref_kwargs: dict[str, Any] = {}
            based_on = None
            if view_type in DERIVED_VIEW_TYPES:
                if front_view is None:
                    front_view = await _latest_front_candidate(
                        db, character_id, sheet_revision
                    )
                if front_view is None:
                    raise RuntimeError("front missing at finalize")
                based_on = front_view.id
                ref_kwargs = {
                    "ref_sheet_revision": sheet_revision,
                    "ref_sheet_view_id": front_view.id,
                    "ref_asset_sha256": front_view.asset_sha256,
                    "ref_kind": "sheet_view",
                }

            await guard.record_provenance(
                db,
                artifact_id=artifact_id,
                kind="sheet_view",
                generator=f"sheet_view:{getattr(provider, 'model', 'provider')}:{view_type}",
                character_id=character_id,
                url=local_url,
                task_id=task_id,
                capability_profile_version=profile_version,
                asset_sha256=asset_sha256,
                is_current=False,
                require_media=True,
                metadata={
                    "view_type": view_type,
                    "provider_used_reference": bool(used_refs),
                },
                **ref_kwargs,
            )

            attempt = await _next_attempt(db, character_id, sheet_revision, view_type)
            face_status = resolve_view_face_presence(local_url, view_type=view_type)
            view = CharacterView(
                id=uuid.uuid4().hex,
                character_id=character_id,
                sheet_revision=sheet_revision,
                view_type=view_type,
                attempt=attempt,
                state="candidate",
                based_on_view_id=based_on,
                artifact_id=artifact_id,
                url=local_url,
                thumbnail_url=local_url,
                asset_sha256=asset_sha256,
                face_presence_status=face_status,
                row_version=0,
                task_id=task_id,
                created_at=datetime.utcnow(),
            )
            db.add(view)
            await db.flush()

            lease_row = await db.get(TaskLease, op_key)
            if lease_row is not None:
                lease_row.status = "released"
            if view_type == "front":
                front_view = view
            done.append(view_type)
            await _update_progress(db, task, done, len(ordered))
            await db.commit()

    # Package complete → pending_confirm
    async with factory() as db:
        task = await db.get(Task, task_id)
        char = await db.get(Character, character_id)
        if task is None or char is None:
            return
        if char.sheet_revision == sheet_revision:
            try:
                await guard.cas_update_character_sheet(
                    db,
                    character_id,
                    char.sheet_row_version,
                    sheet_phase="pending_confirm",
                )
            except guard.GuardError:
                logger.warning(
                    "could not CAS phase to pending_confirm for character %s",
                    character_id,
                )
        task.status = "completed"
        task.progress = 100
        task.completed_at = datetime.utcnow()
        task.result = {
            "character_id": character_id,
            "sheet_revision": sheet_revision,
            "done_views": done,
        }
        await _release_task_leases(db, task_id, worker_id, status="released")
        await db.commit()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _ordered_view_types(view_types: list[str]) -> list[str]:
    preferred = list(VIEW_TYPES)
    selected = [vt for vt in preferred if vt in view_types]
    for vt in view_types:
        if vt not in selected:
            selected.append(vt)
    # Front must lead whenever present.
    if "front" in selected:
        selected = ["front"] + [vt for vt in selected if vt != "front"]
    return selected


def _reference_payload(
    front: Optional[CharacterView], *, view_type: str = ""
) -> Optional[list[str]]:
    if front is None or not front.url:
        return None
    # face45 only needs the upper body for clothing/face lock — smaller wire payload.
    crop = "upper" if view_type == "face45" else "full"
    wire = storage_image_reference(front.url, crop=crop)
    return [wire] if wire else None


def _force_localize_bytes(char: Character, remote_url: str, fallback_url: str) -> str:
    """Best-effort write bytes into storage so sha256 is available."""
    from ..api.characters import _localize_character_image, _is_local_storage_url

    if _is_local_storage_url(fallback_url):
        return fallback_url
    try:
        return _localize_character_image(char, remote_url)
    except Exception:
        # Last resort: write a tiny placeholder so require_media can proceed only
        # if caller already has remote content — prefer failure over fake bytes.
        return fallback_url


def _is_transient_provider_error(exc: Exception) -> bool:
    text = str(exc).lower()
    if any(code in text for code in (" 429 ", " 503 ", " 502 ", " 504 ")):
        return True
    name = type(exc).__name__.lower()
    return any(tok in name for tok in ("timeout", "temporarily", "connecterror"))


async def _call_image_provider(
    provider,
    prompt: str,
    refs: Optional[list[str]],
    *,
    require_refs: bool = False,
) -> tuple[list[str], bool]:
    """Generate an image; return ``(urls, used_reference_images)``.

    When ``require_refs`` is true (side/back wardrobe lock), never silently fall
    back to text-only — wrong clothes are worse than a failed retry.
    """

    async def _once(use_refs: bool) -> list[str]:
        # Agnes img2img is flaky/unsupported on tall 9:16 sizes like 768x1344;
        # prefer 768x1024 when locking wardrobe via reference images.
        size = "768x1024" if (use_refs and refs) else "768x1344"
        kwargs: dict[str, Any] = {"prompt": prompt, "size": size, "n": 1}
        if use_refs and refs:
            kwargs["reference_images"] = refs
        try:
            return await provider.generate_image(**kwargs)
        except TypeError:
            kwargs.pop("reference_images", None)
            if use_refs and require_refs:
                raise
            return await provider.generate_image(**kwargs)

    if refs:
        last_exc: Optional[Exception] = None
        for attempt in range(1, 5):
            try:
                urls = await _once(True)
                return urls, True
            except Exception as exc:
                last_exc = exc
                if attempt >= 4 or not _is_transient_provider_error(exc):
                    break
                delay = min(24.0, 2.5 * attempt)
                logger.warning(
                    "image provider ref error (attempt %s/4), retry in %.1fs: %s",
                    attempt,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
        if require_refs:
            assert last_exc is not None
            raise last_exc
        logger.warning("reference-guided generation failed; falling back to text-only")

    # Text-only path (front, or face45 soft fallback).
    last_exc = None
    for attempt in range(1, 4):
        try:
            urls = await _once(False)
            return urls, False
        except Exception as exc:
            last_exc = exc
            if attempt >= 3 or not _is_transient_provider_error(exc):
                break
            await asyncio.sleep(min(20.0, 2.0 * attempt))
    assert last_exc is not None
    raise last_exc


async def _claim_task_leases(
    db: AsyncSession, task: Task, worker_id: str
) -> list[Lease]:
    rows = (
        await db.execute(
            select(TaskLease).where(
                TaskLease.task_id == task.id,
                TaskLease.status.in_(("pending", "leased", "processing")),
            )
        )
    ).scalars().all()
    if not rows:
        return []
    # Skip if another live worker already owns them.
    for row in rows:
        if (
            row.status in {"leased", "processing"}
            and row.worker_id
            and row.worker_id != worker_id
            and row.lease_until
            and row.lease_until > datetime.utcnow()
        ):
            return []

    now = datetime.utcnow()
    until = now + _LEASE_TTL
    claimed: list[Lease] = []
    for row in rows:
        token = uuid.uuid4().hex
        row.worker_id = worker_id
        row.lease_token = token
        row.lease_until = until
        row.status = "processing"
        row.attempt = (row.attempt or 0) + 1
        claimed.append(
            Lease(row.operation_key, worker_id, row.lease_epoch, token, row.operation)
        )
    task.status = "leased"
    await db.flush()
    return claimed


async def _release_task_leases(
    db: AsyncSession, task_id: int, worker_id: str, *, status: str
) -> None:
    rows = (
        await db.execute(select(TaskLease).where(TaskLease.task_id == task_id))
    ).scalars().all()
    for row in rows:
        if row.worker_id == worker_id and row.status in {"pending", "leased", "processing"}:
            row.status = status


async def _fail_task(db: AsyncSession, task: Task, message: str) -> None:
    task.status = "failed"
    task.error_message = message
    task.completed_at = datetime.utcnow()
    task.progress = task.progress or 0


async def _update_progress(
    db: AsyncSession, task: Task, done: list[str], total: int
) -> None:
    task.checkpoint = {"done_views": list(done)}
    task.progress = int(round(100 * len(done) / max(1, total)))
    await db.flush()


async def _usable_view_slot(
    db: AsyncSession,
    character_id: int,
    sheet_revision: int,
    view_type: str,
) -> Optional[CharacterView]:
    return (
        await db.execute(
            select(CharacterView)
            .where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == sheet_revision,
                CharacterView.view_type == view_type,
                CharacterView.state.in_(("candidate", "accepted")),
            )
            .order_by(CharacterView.attempt.asc())
            .limit(1)
        )
    ).scalars().first()


async def _existing_candidate_for_task(
    db: AsyncSession,
    character_id: int,
    sheet_revision: int,
    view_type: str,
    task_id: int,
) -> Optional[CharacterView]:
    return (
        await db.execute(
            select(CharacterView).where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == sheet_revision,
                CharacterView.view_type == view_type,
                CharacterView.task_id == task_id,
                CharacterView.state == "candidate",
            )
        )
    ).scalars().first()


async def _latest_front_candidate(
    db: AsyncSession, character_id: int, sheet_revision: int
) -> Optional[CharacterView]:
    """Prefer accepted, then the earliest stable candidate (not newest redraw)."""
    accepted = (
        await db.execute(
            select(CharacterView)
            .where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == sheet_revision,
                CharacterView.view_type == "front",
                CharacterView.state == "accepted",
            )
            .order_by(CharacterView.attempt.desc())
            .limit(1)
        )
    ).scalars().first()
    if accepted is not None:
        return accepted
    return (
        await db.execute(
            select(CharacterView)
            .where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == sheet_revision,
                CharacterView.view_type == "front",
                CharacterView.state == "candidate",
            )
            .order_by(CharacterView.attempt.asc())
            .limit(1)
        )
    ).scalars().first()


async def _next_attempt(
    db: AsyncSession, character_id: int, sheet_revision: int, view_type: str
) -> int:
    current = (
        await db.execute(
            select(func.max(CharacterView.attempt)).where(
                CharacterView.character_id == character_id,
                CharacterView.sheet_revision == sheet_revision,
                CharacterView.view_type == view_type,
            )
        )
    ).scalar_one()
    # NOTE: max() can be 0; do not use `current or -1` (0 is falsy).
    return 0 if current is None else int(current) + 1


async def _ensure_image_capability_profile(
    db: AsyncSession,
) -> ProviderCapabilityProfile:
    existing = (
        await db.execute(
            select(ProviderCapabilityProfile).where(
                ProviderCapabilityProfile.service_type == "image",
                ProviderCapabilityProfile.status == "verified",
            )
        )
    ).scalars().first()
    if existing is not None:
        return existing

    cfg = (
        await db.execute(
            select(AIConfig).where(
                AIConfig.service_type == "image",
                AIConfig.is_default == True,  # noqa: E712
            )
        )
    ).scalar_one_or_none()
    if cfg is None:
        cfg = (
            await db.execute(
                select(AIConfig).where(AIConfig.service_type == "image").limit(1)
            )
        ).scalar_one_or_none()
    provider = (cfg.provider if cfg else "runtime") or "runtime"
    model = (cfg.model if cfg else "default") or "default"
    endpoint = (cfg.base_url if cfg else "local") or "local"
    version = f"{provider}:image:runtime"
    endpoint_hash = hashlib.sha256(endpoint.encode()).hexdigest()[:12]
    profile = ProviderCapabilityProfile(
        version=version,
        provider=provider,
        service_type="image",
        model=model,
        endpoint_hash=endpoint_hash,
        status="verified",
        accepts_reference_images=True,
        accepts_data_uri=True,
        max_reference_images=4,
        max_single_wire_bytes=8 * 1024 * 1024,
        max_request_body_bytes=32 * 1024 * 1024,
        combined_input_mode="both",
        verified_at=datetime.utcnow(),
        created_at=datetime.utcnow(),
    )
    db.add(profile)
    await db.flush()
    return profile


__all__ = [
    "start_sheet_views_worker",
    "stop_sheet_views_worker",
    "kick_sheet_views_worker",
    "process_next_pending_task",
    "process_next_unchecked_face_presence",
    "run_sheet_views_task",
]
