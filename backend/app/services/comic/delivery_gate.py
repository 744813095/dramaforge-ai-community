"""漫剧交货门：配音/成片质检不过就不能成为当前可发布成片。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import STORAGE_DIR
from ...database import get_session_factory
from ...models.comic_production import ComicProductionRun
from ...models.storyboard import Storyboard

COMIC_RUN_LEASE_SECONDS = 600


class ComicDeliveryError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        failed_shot_numbers: Optional[list[int]] = None,
        issues: Optional[list[dict]] = None,
        overridden_shots: Optional[list[int]] = None,
        candidate_relative_path: Optional[str] = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.failed_shot_numbers = list(failed_shot_numbers or [])
        self.issues = list(issues or [])
        self.overridden_shots = list(overridden_shots or [])
        self.candidate_relative_path = candidate_relative_path

    def http_detail(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "error_context": {
                "failed_shot_numbers": self.failed_shot_numbers,
                "issues": self.issues,
                "overridden_shots": self.overridden_shots,
                **({"candidate_relative_path": self.candidate_relative_path} if self.candidate_relative_path else {}),
            },
        }


def qc_detail(code: str, message: str) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "override_note": None,
        "overridden_at": None,
    }


def publish_video_path(episode_id: int) -> Any:
    return STORAGE_DIR / "exports" / f"comic_episode_{episode_id}" / "episode.mp4"


def voice_tag_path(episode_id: int, shot_index: int):
    return (
        STORAGE_DIR
        / "exports"
        / f"comic_episode_{episode_id}"
        / "comic_work"
        / f"voice_{shot_index}.tag"
    )


class SayFallbackTTS:
    """云端配音失败时改用本机 say。静音仍然不算成功。"""

    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self.fallback_uses = 0

    async def synthesize_speech(self, text: str, out_path: str, **voice_options):
        if self.primary is None:
            return await self.fallback.synthesize_speech(text, out_path)
        try:
            return await asyncio.wait_for(
                self.primary.synthesize_speech(text, out_path, **voice_options),
                timeout=30,
            )
        except Exception:
            if self.fallback is None:
                raise
            self.fallback_uses += 1
            return await self.fallback.synthesize_speech(text, out_path)


async def resolve_comic_tts_provider(db: AsyncSession):
    """云端 TTS 降级链优先；单次失败或未配置时用本机 say。都没有则返回 None。"""
    from ...ai.manager import AIManager
    from ..ai_video.local_tts import build_local_tts_provider

    primary = None
    try:
        primary = await AIManager(db).get_tts_provider_chain()
    except ValueError:
        primary = None
    fallback = await build_local_tts_provider()
    if primary is None:
        return fallback
    if fallback is None:
        return primary
    return SayFallbackTTS(primary, fallback)


async def comic_tts_configured(db: AsyncSession) -> bool:
    from ...ai.manager import AIManager
    from ..ai_video.local_tts import find_say_executable

    try:
        await AIManager(db).get_tts_provider_chain()
        return True
    except ValueError:
        return find_say_executable() is not None


async def persist_compose_progress(
    episode_id: int,
    run_id: Optional[str],
    checkpoint: dict,
    shot_update: Optional[dict],
) -> None:
    """短事务提交镜头状态和运行进度，避免阶段任务回滚把待修信息清掉。"""
    factory = get_session_factory()
    async with factory() as session:
        if run_id:
            run = await session.get(ComicProductionRun, run_id)
            if run is not None:
                summary = dict(run.output_summary or {})
                summary["checkpoint"] = {
                    "voiced_shot_numbers": list(checkpoint.get("voiced_shot_numbers") or []),
                    "failed_shots": list(checkpoint.get("failed_shots") or []),
                    "overridden_shots": list(checkpoint.get("overridden_shots") or []),
                }
                run.output_summary = summary
                run.updated_at = datetime.utcnow()
        update = shot_update or {}
        if update.get("touch_qc"):
            sb = (
                await session.execute(
                    select(Storyboard).where(
                        Storyboard.episode_id == episode_id,
                        Storyboard.shot_number == update["shot_number"],
                    )
                )
            ).scalar_one_or_none()
            if sb is not None:
                sb.qc_status = update["qc_status"]
                if update.get("attempt_inc"):
                    sb.qc_attempts = int(sb.qc_attempts or 0) + int(update["attempt_inc"])
                if "qc_detail" in update:
                    sb.qc_detail = update["qc_detail"]
        await session.commit()


async def finish_compose_run(
    run_id: str,
    *,
    status: str,
    error: Optional[ComicDeliveryError] = None,
) -> None:
    factory = get_session_factory()
    async with factory() as session:
        run = await session.get(ComicProductionRun, run_id)
        if run is None:
            return
        run.status = status
        run.updated_at = datetime.utcnow()
        if status in {"succeeded", "failed", "interrupted"}:
            run.progress = 100
            if run.completed_at is None:
                run.completed_at = datetime.utcnow()
        if error is not None:
            run.error_code = error.code
            run.error_message = error.message
            run.error_context = error.http_detail()["error_context"]
        await session.commit()


async def reclaim_stale_comic_runs(db: AsyncSession, *, now: Optional[datetime] = None) -> int:
    """把超过租约仍停在 running / queued 的漫剧阶段任务标成 interrupted。不自动重开。"""
    now = now or datetime.utcnow()
    cutoff = now - timedelta(seconds=COMIC_RUN_LEASE_SECONDS)
    # Test the lease and transition in the same write as a concurrent segment checkpoint.
    changed = await db.execute(update(ComicProductionRun).where(
        ComicProductionRun.status == "running",
        func.coalesce(ComicProductionRun.updated_at, ComicProductionRun.started_at,
                      ComicProductionRun.created_at) < cutoff,
    ).values(status="interrupted", error_code="lease_expired", error_message="生产步骤超时未更新，已中断",
             current_item="租约过期", updated_at=now, completed_at=func.coalesce(ComicProductionRun.completed_at, now)))
    # 排队超时的任务同样要回收：进程重启后内存里的排队任务不会再有执行者，
    # 只回收 running 会让这些 queued 永久占位，把该集后续所有步骤都顶成 409。
    stale_queued = await db.execute(update(ComicProductionRun).where(
        ComicProductionRun.status == "queued",
        ComicProductionRun.created_at < cutoff,
    ).values(status="interrupted", error_code="queue_expired", error_message="生产任务排队超时未启动，已中断",
             current_item="排队超时", updated_at=now, completed_at=func.coalesce(ComicProductionRun.completed_at, now)))
    return changed.rowcount + stale_queued.rowcount


async def comic_publish_block_reason(
    db: AsyncSession,
    episode_id: int,
    storyboards: Optional[list[Storyboard]] = None,
) -> Optional[str]:
    if storyboards is None:
        storyboards = list(
            (
                await db.execute(
                    select(Storyboard)
                    .execution_options(populate_existing=True)
                    .where(Storyboard.episode_id == episode_id)
                    .order_by(Storyboard.shot_number)
                )
            ).scalars().all()
        )
    dialogue = [sb for sb in storyboards if (sb.dialogue or "").strip()]
    for sb in dialogue:
        if sb.qc_status not in {"qc_passed", "qc_passed_override"}:
            return f"镜头 {sb.shot_number} 尚未通过交货门"
    if dialogue and not await comic_tts_configured(db):
        return "未配置配音，且本机 say 不可用"
    mp4 = publish_video_path(episode_id)
    if not mp4.exists() or mp4.stat().st_size <= 0:
        return "成片未生成，请先合成"
    latest = (
        await db.execute(
            select(ComicProductionRun)
            .execution_options(populate_existing=True)
            .where(
                ComicProductionRun.episode_id == episode_id,
                ComicProductionRun.stage == "compose",
            )
            .order_by(ComicProductionRun.created_at.desc())
        )
    ).scalars().first()
    if latest is None or latest.status != "succeeded":
        return "最近一次合成未通过交货门"
    return None


def archive_approved_candidate(candidate: Path, out_path: Path) -> Path:
    """Archive the exact approved bytes independently of the replaceable episode.mp4."""
    versions = out_path.parent / "versions"
    versions.mkdir(exist_ok=True)
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=versions, suffix=".partial", delete=False) as temp:
        staged = Path(temp.name)
    try:
        with candidate.open("rb") as source, staged.open("wb") as dest:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
                dest.write(chunk)
        if staged.stat().st_size == 0:
            raise ValueError("合成视频为空，无法归档")
        version = versions / (digest.hexdigest() + ".mp4")
        try:
            os.link(staged, version)
        except FileExistsError:
            if version.stat().st_size != staged.stat().st_size:
                raise ValueError("存档版本与成片大小不符")
        return version
    finally:
        staged.unlink(missing_ok=True)


def place_candidate(candidate, out_path, *, publish: bool):
    """通过则替换当前成片；不通过则挪到 rejected/，不改已有的可发布文件。"""
    if publish:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(candidate, out_path)
        return out_path
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%S%f")
    dest = out_path.parent / "rejected" / stamp / "episode.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(candidate), dest)
    return dest
