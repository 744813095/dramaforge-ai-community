"""混剪（v3）：智能选图生视频镜 + 并发生成 + 全比例覆盖。

策略：
- 默认开启"激进"模式：尽可能多选图生视频（开场 + 反转 + 情绪 + 关键台词），上限可配置
- 并发调度：asyncio.Semaphore 限并发，避免打爆视频 API
- 自动降级：单镜失败 → 退回真视差（绝不卡整集）
- 复用：同集内同一张 first_frame_image 命中已生成的视频直接复用
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from weakref import WeakValueDictionary

from sqlalchemy.ext.asyncio import AsyncSession

from ...ai.providers.video_provider import (
    _retry_after_seconds,
    check_video_task_throttled,
    video_account_key,
    video_query_id,
)
from ...config import STORAGE_DIR
from ..motion_floor import ensure_motion_floor
from ..media.constants import VIDEO_ENCODE_ARGS
from ..media.download import download_video
from ..media.ffmpeg import probe_duration, run_ffmpeg
from .images import localize_image_url, resolve_local_image_path
from .video_receipts import receipt_key, record_video_event
from .props import prop_direction
from .. import media_artifact

logger = logging.getLogger(__name__)
_shot_locks: WeakValueDictionary = WeakValueDictionary()


VERTICAL_VIDEO_HINT = (
    "CRITICAL: native vertical portrait 9:16, 1080x1920, subject centered, "
    "no letterbox, no horizontal framing."
)

# beat 优先级
_HOOK_BEATS = frozenset({"hook", "reveal", "action", "climax", "twist"})
_EMOTION_BEATS = frozenset({"emotional", "anger", "shout", "cry", "laugh", "fight"})
_DIALOGUE_HEAVY = frozenset({"dialogue_heavy", "monologue"})


def _beat_priority(beat: str) -> int:
    """镜优先级打分（越高越优先选图生视频）。"""
    beat = (beat or "").strip().lower()
    if beat in {"hook", "climax", "twist"}:
        return 100
    if beat in {"reveal", "action"}:
        return 80
    if beat in {"anger", "shout", "fight", "cry"}:
        return 70
    if beat in {"emotional", "laugh"}:
        return 60
    if beat in {"suspense"}:
        return 50
    if beat in {"dialogue_heavy", "monologue"}:
        return 40
    return 0


# ── Provider 路由表（按 Wan3.0 官方建议 + 漫剧成本优化） ──
# 设计原则：
# 1. 大景/建立镜头/氛围/风格化/动画 → 走 Wan3.0（官方强项 + 成本最优）
# 2. 真人特写/情绪表演/口型对白 → 走 Seedance（动作完整 + 表情自然）
# 3. 关键人物戏 hook/climax → 走 MiniMax（高保真）
# 4. 默认 fallback → duoyuanx（兼容现状，不破坏现有 50+ 集生产）
#
# 查找顺序：精确 (shot_type, beat) → 通配 shot_type → 通配 beat → fallback
_ROUTING_TABLE: dict[tuple[str, str], str] = {
    # ── Wan3.0 强项 ──
    ("全景", "*"): "wan3",
    ("远景", "*"): "wan3",
    ("建立镜头", "*"): "wan3",
    ("大远景", "*"): "wan3",
    # 风格化 / 动画 / 氛围镜头
    ("*", "animation"): "wan3",
    ("*", "atmosphere"): "wan3",
    ("*", "environment"): "wan3",
    ("*", "bulk"): "wan3-fast",
    # ── Seedance 强项：情绪表演 + 口型对白 ──
    ("特写", "*"): "seedance",
    ("近景", "*"): "seedance",
    ("特写", "emotional"): "seedance",
    ("近景", "emotional"): "seedance",
    ("特写", "dialogue_heavy"): "seedance",
    ("近景", "dialogue_heavy"): "seedance",
    ("特写", "monologue"): "seedance",
    ("*", "anger"): "seedance",
    ("*", "shout"): "seedance",
    ("*", "fight"): "seedance",
    ("*", "cry"): "seedance",
    ("*", "emotional"): "seedance",           # 情绪镜头通配命中
    ("*", "laugh"): "seedance",
    ("*", "dialogue_heavy"): "seedance",      # 长对白通配命中
    ("*", "monologue"): "seedance",
    ("*", "suspense"): "seedance",             # suspense 也算情绪
    # ── MiniMax 强项：关键人物戏 hook/climax ──
    ("*", "hook"): "minimax",
    ("*", "climax"): "minimax",
    ("*", "twist"): "minimax",
    # ── 中景（有/无对白）：混合决策 ──
    # 中景 + 长对白 → Seedance（口型同步）
    ("中景", "dialogue_heavy"): "seedance",
    ("中景", "monologue"): "seedance",
    # 中景 + 关键动作 → MiniMax
    ("中景", "action"): "minimax",
    # 中景 + 普通 → Wan3.0（性价比）
    ("中景", "*"): "wan3",
}

# Fallback 链：当首选 provider 不可用时按序降级（不可用包括未配置 / 限流 / 失败）
PROVIDER_FALLBACK_CHAIN: dict[str, list[str]] = {
    "wan3": ["wan3-fast", "duoyuanx", "agnes", "minimax"],
    "wan3-fast": ["wan3", "duoyuanx", "agnes"],
    "wan3-batch": ["wan3", "duoyuanx", "agnes"],
    "seedance": ["minimax", "duoyuanx", "agnes"],
    "minimax": ["duoyuanx", "agnes", "seedance"],
    "duoyuanx": ["agnes", "minimax", "seedance"],
    "agnes": ["duoyuanx", "minimax"],
}


def _route_provider_for_shot(sb) -> str:
    """根据 shot_type + beat 返回 Wan3.0 时代的"按镜头分工"路由结果。

    纯函数，可单元测试；不改任何现有行为，只在调用 generate_hybrid_batch 时
    提供新的可选参数 ``provider_override``。

    兼容性：shot_type / beat 为空 / 缺失 / 不规范 → 走 fallback ``duoyuanx``，
    保证旧 storyboard 不会被错误路由到 Wan3.0。
    """
    raw_shot_type = getattr(sb, "shot_type", "") or ""
    shot_type = raw_shot_type.strip()

    motion = getattr(sb, "motion", None) or {}
    raw_beat = motion.get("beat") if isinstance(motion, dict) else ""
    beat = (raw_beat or "").strip().lower()

    # shot_type 缺失/空 时：仍尝试 beat 通配（情绪镜头不浪费 beat 信息）
    if not shot_type:
        if ("*", beat) in _ROUTING_TABLE:
            return _ROUTING_TABLE[("*", beat)]
        return "duoyuanx"

    # 精确匹配
    if (shot_type, beat) in _ROUTING_TABLE:
        return _ROUTING_TABLE[(shot_type, beat)]
    # 通配 shot_type
    if (shot_type, "*") in _ROUTING_TABLE:
        return _ROUTING_TABLE[(shot_type, "*")]
    # 通配 beat
    if ("*", beat) in _ROUTING_TABLE:
        return _ROUTING_TABLE[("*", beat)]
    # 完全 fallback：保持现状（不破坏现有 50+ 集生产）
    return "duoyuanx"


def _get_fallback_chain(primary: str) -> list[str]:
    """返回 primary 失败后的降级 provider 列表（不含 primary 本身）。"""
    return PROVIDER_FALLBACK_CHAIN.get(primary, ["duoyuanx", "agnes", "minimax"])


def select_hybrid_shot_numbers(storyboards: list, *, max_clips: int = 4) -> list[int]:
    """v3.1：按优先级打分 + 强制首镜 + 节奏散开。

    目标：尽量选满 max_clips 镜图生视频（之前只选 4 镜，30 镜集比例才 13%）。
    策略：
    1. 第一镜必选
    2. 按 _beat_priority 打分 + 大段台词加分 + 前 1/3 镜头加权
    3. 入选项之间至少隔 1 镜（避免 i2v 连着 2 镜节奏过密）
    4. 填到 max_clips 后再补 max_clips/2 个低分镜（保底节奏丰富度）
    """
    if not storyboards or max_clips <= 0:
        return []

    # 镜打分
    scored: list[tuple[int, float, int]] = []
    for idx, sb in enumerate(storyboards):
        motion = sb.motion if isinstance(sb.motion, dict) else {}
        beat = (motion.get("beat") or "").strip().lower()
        score = _beat_priority(beat)
        # 大段台词加分（> 30 字）
        if len(sb.dialogue or "") > 30:
            score += 10
        # 散落在前的镜再加分（前 1/3 是留存关键）
        if idx < max(len(storyboards) // 3, 3):
            score += 15
        scored.append((sb.shot_number, score, idx))

    # 按分数降序排
    scored.sort(key=lambda x: (-x[1], x[0]))

    picks: list[int] = []
    # 第一镜强制入选
    if storyboards:
        picks.append(storyboards[0].shot_number)

    # 按分数填到 max_clips（至少隔 1 镜）
    last_pick_idx = 0
    for sn, score, idx in scored:
        if len(picks) >= max_clips:
            break
        if sn in picks:
            continue
        if score <= 0:
            continue
        if picks and idx - last_pick_idx < 2:
            continue
        picks.append(sn)
        last_pick_idx = idx

    # 第二轮：填到 max_clips（即使隔镜限制也允许入选）
    if len(picks) < max_clips:
        for sn, score, idx in scored:
            if len(picks) >= max_clips:
                break
            if sn not in picks and score > 0:
                picks.append(sn)

    # 第三轮：低分兜底，再补 max_clips/2 个（保证视觉丰富度）
    target = max_clips + max(2, max_clips // 2)
    if len(picks) < target:
        for sn, _, _ in scored:
            if len(picks) >= target:
                break
            if sn not in picks:
                picks.append(sn)

    return sorted(set(picks))[:max_clips]


def build_i2v_prompt(sb, *, description: str = "") -> str:
    landscape = (getattr(sb, "motion", None) or {}).get("landscape_drama")
    parts = [
        "Native landscape 16:9, preserve screen direction and prop continuity." if landscape else VERTICAL_VIDEO_HINT,
        prop_direction(sb.motion, video=True) if landscape else "",
        (getattr(sb, "motion", None) or {}).get("performance_direction") or description or sb.description or "",
        sb.dialogue or "",
        "Subtle character motion, cinematic drama, same outfit as reference image.",
    ]
    prompt = " ".join(p for p in parts if p).strip()[:1600]
    # 运动量下限：先夹到 1600 再补，避免分句被截断吃掉（它比正文尾巴重要）。
    # 幂等，且永不抛异常 —— 见 services/motion_floor.py。
    return ensure_motion_floor(
        prompt,
        action_hint=getattr(sb, "action", "") or description or sb.description or "",
    )


async def _download_video_to_local(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("/storage/"):
        src = STORAGE_DIR / url.removeprefix("/storage/")
        if src.exists():
            shutil.copyfile(src, dest)
            return dest
    if url.startswith("http://") or url.startswith("https://"):
        return await download_video(url, dest)
    raise RuntimeError(f"无法解析视频地址: {url[:80]}")


DEFAULT_ADMISSION_COOLDOWN = 60


class VideoAdmissionDeferred(RuntimeError):
    def __init__(self, message, status, retry_at):
        super().__init__(message)
        self.status = status
        self.retry_at = retry_at


class VideoBillingStop(RuntimeError):
    """The provider explicitly refused a new submission for billing or quota."""


@asynccontextmanager
async def _submission_slot(provider, *, landscape, on_status, before_submit=None, on_billing_stop=None):
    if not landscape:
        yield
        return
    from .tasks import claim_video_submission, finish_video_submission

    account = video_account_key(provider)
    owner = uuid.uuid4().hex
    waiting = False
    while True:
        if before_submit:
            before_submit()
        held = claim_video_submission(account, owner)
        if not held:
            break
        if held["status"] != "submitting":
            raise VideoAdmissionDeferred(f"账户冷却中，本镜未提交。上次拒绝原因：{held['reason']}",
                                         held["status"], held["until"])
        if on_status and not waiting:
            on_status("waiting", "等待同一供应商账户的上一笔提交返回")
            waiting = True
        await asyncio.sleep(0.5)
    refusal = None
    try:
        if before_submit:
            before_submit()
        if on_status:
            on_status("submitting", "正在提交动作视频")
        yield
    except VideoBillingStop:
        raise
    except Exception as exc:
        message = str(exc)
        cause = getattr(exc, "__cause__", None)
        response = getattr(cause, "response", None) or getattr(exc, "response", None)
        http_status = re.search(r"\bHTTP\s+(\d{3})\b", message, re.I)
        code = getattr(response, "status_code", None) or (int(http_status[1]) if http_status else None)
        payload = {}
        try:
            payload = response.json() if response is not None else json.JSONDecoder().raw_decode(message[message.index("{"):])[0]
        except (ValueError, TypeError):
            pass
        detail = (payload.get("error") or payload) if isinstance(payload, dict) else {}
        vendor_code = str(detail.get("code") or "").lower() if isinstance(detail, dict) else ""
        if not vendor_code and not payload:
            match = re.search(r"\b(video_queue_full|rate_limit_exceeded|1302|1303|1305)\b", message, re.I)
            vendor_code = match[1].lower() if match else ""
        quota_codes = {"insufficient_quota", "insufficient_balance", "quota_exhausted",
                       "billing_hard_limit_reached", "payment_required"}
        quota_markers = ("余额不足", "欠费", "积分不足", "套餐额度不足", "套餐额度已用完",
                         "insufficient_quota", "insufficient_balance", "insufficient balance",
                         "insufficient quota", "billing_hard_limit_reached")
        if code == 402 or vendor_code in quota_codes or any(mark in message.lower() for mark in quota_markers):
            billing_stop = VideoBillingStop(f"供应商账务或额度预检未通过：{message}")
            # Notify the local batch before releasing the shared submit slot.
            if on_billing_stop:
                on_billing_stop(billing_stop)
            raise billing_stop from exc
        if any(mark in message.lower() for mark in ("invalid_api_key", "invalid_parameter")):
            raise
        if code == 503 and vendor_code == "video_queue_full":
            status = "queue_full"
        elif code == 429 and vendor_code in ("rate_limit_exceeded", "1302", "1303", "1305"):
            status = "rate_limited"
        else:
            raise
        after = _retry_after_seconds(getattr(response, "headers", None))
        until = time.time() + (after if after is not None else DEFAULT_ADMISSION_COOLDOWN)
        refusal = VideoAdmissionDeferred(message, status, until)
        raise refusal from exc
    finally:
        finish_video_submission(account, owner, until=refusal.retry_at if refusal else 0,
                                status=refusal.status if refusal else "", reason=str(refusal or "")[:700])


class VideoTaskFailed(RuntimeError):
    pass


async def _poll_video_result(provider, api_task_id: str, *, max_wait: int = 60) -> dict:
    """轮询视频任务结果，每次间隔 10s，最多 max_wait 次（默认 10 分钟）。"""
    for attempt in range(max_wait):
        if not hasattr(provider, "check_video_task"):
            break
        try:
            result = await check_video_task_throttled(provider, api_task_id)
        except Exception as exc:
            logger.warning("poll 异常 (attempt=%d): %s", attempt, exc)
            await asyncio.sleep(10)
            continue
        st = (result.get("status") or "").lower()
        if st == "succeeded":
            return result
        if st == "failed":
            raw = result.get("raw") or {}
            raise VideoTaskFailed(str(raw.get("error") or raw.get("message") or "图生视频失败"))
        await asyncio.sleep(10)
    raise RuntimeError("图生视频超时")


async def _fit_video_duration(src: Path, dest: Path, target: float) -> Path:
    dur = await probe_duration(src)
    if dur <= 0:
        shutil.copyfile(src, dest)
        return dest
    if abs(dur - target) < 0.15:
        shutil.copyfile(src, dest)
        return dest
    if dur > target:
        await run_ffmpeg(["-i", str(src), "-t", f"{target:.3f}", "-c", "copy", str(dest)])
    else:
        await run_ffmpeg([
            "-i", str(src),
            "-filter:v", f"tpad=stop_mode=clone:stop_duration={max(0.1, target - dur):.3f}",
            *VIDEO_ENCODE_ARGS, str(dest),
        ])
    return dest


def _image_hash(image_url: str) -> str:
    """同一张 first_frame_image 命中复用。"""
    return hashlib.md5(image_url.encode("utf-8")).hexdigest()[:12]


async def _generate_single_hybrid(
    provider,
    sb,
    *,
    work_dir: Path,
    target_duration: float,
    reference_images: Optional[list[str]] = None,
    force: bool = False,
    db: Optional[AsyncSession] = None,
    on_status: Optional[Callable[[str, str], None]] = None,
    audit_run_id: Optional[str] = None,
    before_submit=None,
    on_billing_stop: Optional[Callable[[VideoBillingStop], None]] = None,
    before_provider_submit: Optional[Callable[[], Awaitable[bool]]] = None,
    persist_result: bool = True,
) -> Optional[Path]:
    """单镜图生视频生成。"""
    motion = sb.motion if isinstance(sb.motion, dict) else {}

    image_url = sb.first_frame_image
    refs = list(reference_images or [])
    prompt = build_i2v_prompt(sb)
    video_options = {}
    if motion.get("landscape_drama"):
        if motion.get("edit_seconds"):
            prompt += f" 本镜成片将使用开头 {motion['edit_seconds']:g} 秒。起幅即进入表演，让导演指定的可见动作在切点前发生。"
        if "aspect_ratio" in inspect.signature(provider.generate_video).parameters:
            video_options["aspect_ratio"] = "16:9"
    config = getattr(provider, "config", None)
    inputs = [getattr(config, "base_url", ""), getattr(config, "model", ""),
              image_url, prompt, refs[:5], video_options]
    if getattr(sb, "media_generation_token", 0):
        inputs.append(sb.media_generation_token)
    signature = json.dumps(inputs, ensure_ascii=False)
    digest = hashlib.sha256(signature.encode()).hexdigest()[:20]
    pending = work_dir / f"shot_{sb.shot_number:03}_{digest}.task"
    query_id = pending.read_text().strip() if pending.exists() else ""
    reuse_ok = not force
    # 命中复用（Batch 7 stale gate：identity-critical 镜头 URL 非空不算成功）
    from .quality_report import usable_drama_clip
    if sb.video_url and not query_id and not force and (not motion.get("landscape_drama") or usable_drama_clip(sb)):
        if db is not None:
            decision = await media_artifact.evaluate_reuse(
                db,
                kind="video",
                storyboard_id=sb.id,
                expected_token=sb.media_generation_token,
                mark_stale_current=False,
            )
            reuse_ok = decision != media_artifact.REUSE_STALE
        if reuse_ok:
            stored = STORAGE_DIR / sb.video_url.removeprefix("/storage/")
            if stored.is_file() and await probe_duration(stored) > 0:
                if motion.get("landscape_drama"):
                    record_video_event(sb, audit_run_id, "reused", clip=stored)
                    if on_status:
                        on_status("reusing", "已验证原视频")
                    return stored
                out = work_dir / f"hybrid_{sb.shot_number:03}_fit.mp4"
                return await _fit_video_duration(stored, out, target_duration)

    if not sb.first_frame_image:
        return None

    directory = STORAGE_DIR / "comic" / "hybrid" / str(sb.episode_id)
    stored = directory / f"shot_{sb.shot_number:03}_{digest}.mp4"
    video_url = None
    # 崩溃可能发生在文件原子替换后、数据库提交前。只恢复同一输入的完整文件。
    if not query_id and reuse_ok and stored.is_file() and await probe_duration(stored) > 0:
        sb.video_url = "/storage/" + stored.relative_to(STORAGE_DIR).as_posix()
        sb.motion = {**motion, "render_mode": "i2v", "clip_source_frame": image_url}
        if motion.get("landscape_drama"):
            record_video_event(sb, audit_run_id, "recovered", clip=stored, inputs=digest)
        if on_status:
            on_status("recovering", "恢复已落盘视频")
        return stored
    landscape = bool(motion.get("landscape_drama"))
    resuming = bool(query_id)
    receipt = receipt_key(provider, query_id) if resuming and landscape else None
    billing_response = None
    if resuming and landscape:
        receipt = record_video_event(sb, audit_run_id, "resumed", provider=provider, query_id=query_id,
                                     receipt=receipt, inputs=digest)
    if not query_id:
        async with _submission_slot(provider, landscape=motion.get("landscape_drama"), on_status=on_status,
                                    before_submit=before_submit, on_billing_stop=on_billing_stop):
            if before_provider_submit is not None and not await before_provider_submit():
                from .authorization import StoryboardAuthorizationChanged

                raise StoryboardAuthorizationChanged("storyboard_quality_changed")
            submit_options = dict(video_options)
            if motion.get("landscape_drama") and "retry_admission" in inspect.signature(provider.generate_video).parameters:
                submit_options["retry_admission"] = False
            result = await provider.generate_video(
                **submit_options, prompt=prompt, image_url=image_url,
                reference_images=refs[:5] if refs else None,
            )
            query_id = video_query_id(result)
            video_url = result.get("video_url") or result.get("url")
            if query_id and not video_url:
                work_dir.mkdir(parents=True, exist_ok=True)
                temp = pending.with_suffix(".tmp")
                temp.write_text(query_id)
                temp.replace(pending)
            if landscape and (query_id or video_url):
                receipt = receipt_key(provider, query_id)
                record_video_event(sb, audit_run_id, "accepted" if query_id else "direct",
                                   provider=provider, query_id=query_id, receipt=receipt, inputs=digest,
                                   response=result)
    if query_id and not video_url:
        if on_status:
            on_status("polling", f"{'继续查询原任务' if resuming else '供应商已受理'} {query_id}")
        try:
            polled = await _poll_video_result(provider, query_id)
            billing_response = polled
        except VideoTaskFailed:
            if landscape:
                record_video_event(sb, audit_run_id, "failed", provider=provider, query_id=query_id,
                                   receipt=receipt, inputs=digest)
            pending.unlink(missing_ok=True)
            raise
        video_url = (
            polled.get("video_url")
            or polled.get("url")
            or (polled.get("data") or {}).get("url")
        )
    if not video_url:
        raise RuntimeError("图生视频未返回 URL")

    raw = work_dir / f"hybrid_{sb.shot_number:03}_raw.mp4"
    await _download_video_to_local(video_url, raw)
    out = work_dir / f"hybrid_{sb.shot_number:03}_fit.mp4"
    fitted = raw if motion.get("edit_seconds") and motion.get("landscape_drama") else await _fit_video_duration(
        raw, out, min(max(target_duration, 5.0), 8.0)
    )

    # 按输入版本落盘，保留上一版已验证素材。
    directory.mkdir(parents=True, exist_ok=True)
    if landscape and stored.exists() and receipt:
        # A new acceptance for identical inputs is a separate take.
        stored = stored.with_name(f"{stored.stem}_{receipt[:12]}.mp4")
    temp_clip = stored.with_suffix(".part")
    shutil.copyfile(fitted, temp_clip)
    temp_clip.replace(stored)
    if landscape:
        record_video_event(sb, audit_run_id, "completed", provider=provider, query_id=query_id,
                           receipt=receipt, inputs=digest, clip=stored, response=billing_response)
    pending.unlink(missing_ok=True)
    if persist_result:
        sb.video_url = "/storage/" + stored.relative_to(STORAGE_DIR).as_posix()
        if isinstance(motion, dict):
            motion = {**motion, "render_mode": "i2v", "clip_source_frame": image_url}
            sb.motion = motion
    return fitted


async def ensure_hybrid_clip(
    provider,
    sb,
    *,
    work_dir: Path,
    target_duration: float,
    reference_images: Optional[list[str]] = None,
    force: bool = False,
    db: Optional[AsyncSession] = None,
    on_status: Optional[Callable[[str, str], None]] = None,
    audit_run_id: Optional[str] = None,
    before_submit=None,
    on_billing_stop: Optional[Callable[[VideoBillingStop], None]] = None,
    before_provider_submit: Optional[Callable[[], Awaitable[bool]]] = None,
) -> Optional[Path]:
    """兼容旧 API：单镜串行生成。"""
    # 一键任务和单镜修复可能同时命中同一镜；后到者可读取首个任务的回执/成片。
    key = (asyncio.get_running_loop(), work_dir.resolve(), sb.shot_number)
    lock = _shot_locks.setdefault(key, asyncio.Lock())
    async with lock:
        return await _generate_single_hybrid(
            provider, sb,
            work_dir=work_dir,
            target_duration=target_duration,
            reference_images=reference_images,
            force=force,
            db=db,
            audit_run_id=audit_run_id,
            before_submit=before_submit,
            on_billing_stop=on_billing_stop,
            on_status=on_status,
            before_provider_submit=before_provider_submit,
        )


async def generate_hybrid_batch(
    provider,
    storyboards: list,
    *,
    work_dir: Path,
    target_duration_fn,
    reference_fn,
    max_concurrency: int = 2,
    force: bool = False,
    db: Optional[AsyncSession] = None,
    before_provider_submit: Optional[Callable[[], Awaitable[bool]]] = None,
    persist_results: bool = True,
) -> tuple[list[Optional[Path]], list[Exception]]:
    """并发生成多镜图生视频。返回 (clip_paths, errors)。

    - max_concurrency: 同时进行的视频生成任务数（默认 2，避免打爆 API）
    - 单镜失败不影响其他镜
    """
    sem = asyncio.Semaphore(max_concurrency)
    results: list[Optional[Path]] = [None] * len(storyboards)
    errors: list[Exception] = []

    async def _one(idx: int, sb):
        async with sem:
            try:
                target_duration = target_duration_fn(sb)
                if inspect.isawaitable(target_duration):
                    target_duration = await target_duration
                reference_images = reference_fn(sb)
                if inspect.isawaitable(reference_images):
                    reference_images = await reference_images
                clip = await _generate_single_hybrid(
                    provider, sb,
                    work_dir=work_dir,
                    target_duration=target_duration,
                    reference_images=reference_images,
                    force=force,
                    db=db,
                    before_provider_submit=before_provider_submit,
                    persist_result=persist_results,
                )
                results[idx] = clip
            except Exception as exc:
                logger.warning("镜 %d 图生视频失败: %s", sb.shot_number, exc)
                errors.append(exc)

    await asyncio.gather(*[_one(i, sb) for i, sb in enumerate(storyboards)])
    return results, errors


# ── Wan3.0 时代：按镜头分工的 router 集成 ──
# 不改现有 generate_hybrid_batch（保持零回归），新增 router 路径


async def _resolve_video_provider_by_name(
    db: AsyncSession,
    provider_name: str,
) -> Optional["BaseAIProvider"]:
    """从 ai_configs 表按 provider_name 查找 video 服务 provider 实例。

    - 优先取 is_default=1 的 service_type='video' 配置
    - 如果 provider_name 指定，找匹配 provider 字段的配置
    - 找不到返回 None（让 caller 走 fallback 链下一档）
    """
    from sqlalchemy import select

    from ...ai.base import AIProviderConfig
    from ...ai.providers.video_provider import get_video_provider
    from ...models.task import AIConfig

    stmt = select(AIConfig).where(AIConfig.service_type == "video")
    if provider_name:
        # 限定 provider 字段匹配
        stmt = stmt.where(AIConfig.provider == provider_name)
    stmt = stmt.order_by(AIConfig.is_default.desc(), AIConfig.id.asc()).limit(1)
    config = (await db.execute(stmt)).scalar_one_or_none()
    if config is None:
        return None
    return get_video_provider(
        AIProviderConfig(
            provider=config.provider,
            base_url=config.base_url,
            api_key=config.api_key,
            model=config.model or "",
            endpoint=config.endpoint,
            extra_params=config.extra_params,
            config_id=config.id,
        )
    )


async def _generate_with_fallback_chain(
    db: AsyncSession,
    sb,
    *,
    work_dir: Path,
    target_duration: float,
    reference_images: Optional[list[str]] = None,
    force: bool = False,
    primary_provider: Optional[str] = None,
    fallback_chain: Optional[list[str]] = None,
) -> tuple[Optional[Path], str]:
    """单镜图生视频生成：首选 → 降级链。

    Returns:
        (clip_path, used_provider_name)
        - clip_path 为 None 且 used_provider="" 表示所有 provider 都失败
    """
    # 1. 优先路由结果
    chain: list[str] = []
    if primary_provider:
        chain.append(primary_provider)
    chain.extend(fallback_chain or [])

    # 2. 按链试：每个 provider 实例独立尝试
    last_error: Optional[Exception] = None
    for provider_name in chain:
        provider = await _resolve_video_provider_by_name(db, provider_name)
        if provider is None:
            logger.debug(
                "shot %d: provider %s 未在 ai_configs 配置，跳过",
                sb.shot_number,
                provider_name,
            )
            continue
        try:
            clip = await _generate_single_hybrid(
                provider,
                sb,
                work_dir=work_dir,
                target_duration=target_duration,
                reference_images=reference_images,
                force=force,
                db=db,
            )
            if clip is not None:
                # 记录使用过的 provider 到 storyboard
                if isinstance(sb.motion, dict):
                    motion = {**(sb.motion or {}), "video_provider_used": provider_name}
                    sb.motion = motion
                logger.info(
                    "shot %d: 用 %s 生成成功",
                    sb.shot_number,
                    provider_name,
                )
                return clip, provider_name
        except Exception as exc:
            logger.warning(
                "shot %d: provider %s 失败: %s（继续降级）",
                sb.shot_number,
                provider_name,
                exc,
            )
            last_error = exc
            continue

    if last_error is not None:
        raise last_error
    return None, ""


async def generate_hybrid_batch_with_router(
    db: AsyncSession,
    storyboards: list,
    *,
    work_dir: Path,
    target_duration_fn,
    reference_fn,
    max_concurrency: int = 2,
    force: bool = False,
    use_router: bool = True,
    default_provider: str = "duoyuanx",
) -> tuple[list[Optional[Path]], list[Exception], dict[str, int]]:
    """Wan3.0 时代的并发生成：每个 storyboard 按 shot_type × beat 路由 provider。

    Args:
        db: AsyncSession（用于查 ai_configs 表）
        storyboards: 待处理 storyboard 列表
        work_dir: 工作目录
        target_duration_fn: sb → 秒数
        reference_fn: sb → 参考图 URL 列表
        max_concurrency: 并发数（默认 2）
        force: 强制重生成（忽略缓存）
        use_router: True=按 shot_type 路由；False=所有镜头统一用 default_provider
        default_provider: use_router=False 时所有镜都用这个 provider；use_router=True 时
                         当 router 表都没命中时也走它

    Returns:
        (clip_paths, errors, provider_stats)
        provider_stats: {"wan3": 12, "seedance": 3, "duoyuanx": 1}（每 provider 用了多少镜）
    """
    sem = asyncio.Semaphore(max_concurrency)
    results: list[Optional[Path]] = [None] * len(storyboards)
    errors: list[Exception] = []
    provider_stats: dict[str, int] = {}

    async def _one(idx: int, sb):
        async with sem:
            try:
                if use_router:
                    primary = _route_provider_for_shot(sb)
                    fallback = _get_fallback_chain(primary)
                else:
                    primary = default_provider
                    fallback = _get_fallback_chain(default_provider)
                clip, used = await _generate_with_fallback_chain(
                    db,
                    sb,
                    work_dir=work_dir,
                    target_duration=target_duration_fn(sb),
                    reference_images=reference_fn(sb),
                    force=force,
                    primary_provider=primary,
                    fallback_chain=fallback,
                )
                results[idx] = clip
                if used:
                    provider_stats[used] = provider_stats.get(used, 0) + 1
            except Exception as exc:
                logger.warning("镜 %d 图生视频失败: %s", sb.shot_number, exc)
                errors.append(exc)

    await asyncio.gather(*[_one(i, sb) for i, sb in enumerate(storyboards)])
    return results, errors, provider_stats
