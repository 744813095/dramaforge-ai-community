"""单条引流视频的流水线编排。

流程（与 `comic/pipeline.py` 的区别：**全 i2v、零 zoompan**）：

    题材+钩子
      → LLM 出 3-8 镜分镜（带三条硬约束）
      → 每镜生首帧图（Agnes image，1088×1920）
      → 每镜图生视频（Agnes video，121 帧 @24fps ≈ 5s）
      → concat 拼接
      → film_grade 影视化（24fps / 调色 / 颗粒 / 码率管控）
      → burn_captions 字幕

复用（不重造轮子）：
- `ai.manager.AIManager` 取 provider（配置在 DB `ai_configs` 表）
- `ai.providers.video_provider.check_video_task_throttled` / `video_query_id` 轮询
- `media.ffmpeg` 的 ffmpeg/ffprobe 封装
- 本模块的 `film_grade` / `subtitles_overlay` / `prompt`

设计取舍：
- 本次运行的产物写入 `storage_dir/lead/<run_id>/`，已有项目的分镜与分集数据保持独立。
- 单镜失败 → 记 warning 跳过该镜，其余照常成片（一条引流片不该因为一镜失败全废）。
- i2v 并发受 `max_concurrency` 限制，避免打爆 provider 限流。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ...ai.manager import AIManager
from ...ai.providers.video_provider import check_video_task_throttled, video_query_id
from ..media.ffmpeg import probe_duration, run_ffmpeg
from .film_grade import DEFAULT_FILM_PRESET, apply_film_grade
from .prompt import (
    LeadPromptError,
    LeadShot,
    LeadVideoBrief,
    build_first_frame_prompt,
    build_i2v_prompt,
    build_negative_prompt,
    normalize_action,
    validate_brief,
)
from .subtitles_overlay import (
    Caption,
    DEFAULT_CAPTION_STYLE,
    burn_captions,
    captions_from_shots,
)

logger = logging.getLogger(__name__)

# i2v 出片帧数：Agnes 固定 121 帧 @24fps ≈ 5.04s
I2V_CLIP_SECONDS = 5.04
# 轮询：每次间隔 10s，最多 60 次（10 分钟）
POLL_INTERVAL = 10.0
POLL_MAX_ATTEMPTS = 60

SHOT_PLAN_SYSTEM = """根据用户的题材和开场钩子写一份镜头表。返回 JSON 数组，每个对象对应一镜。

分镜供首帧绘制和固定机位的图生视频共用。为每镜选择一个可以拍到的小动作，
在 action 中写一个幅度词，例如「缓慢点头」或「轻轻拨动开关」。把后续动作放进下一镜。
让人物处在画面一侧，宽度约为全幅的三分之一，另一侧留给字幕。需要道具时只放一件，
例如把信封搁在桌角；人物必须拿起道具时再安排接触动作。

每个对象包含以下字段。
- index 使用从 1 开始的整数。
- subject 描述可辨认的人物和衣着，例如「穿深蓝工作服的年轻邮递员」。
- location 指明动作发生的场所。
- action 长度最多 40 字，写出能在画面里看到的变化。
- narration 是最多 22 字的旁白或字幕。
- side 取「左」或「右」。
- prop 写道具和位置，空手时填空字符串。
- shot_type 取「特写」「近景」「中景」「全景」「远景」之一。
"""


class LeadPipelineError(RuntimeError):
    """流水线不可继续的错误。"""


@dataclass
class LeadVideoOptions:
    theme: str
    hook: str
    style_note: str = ""
    cta: str = ""
    film_preset: str = DEFAULT_FILM_PRESET
    caption_style: str = DEFAULT_CAPTION_STYLE
    duration_sec: int = 30
    shot_count: int = 4
    narration_source: str = "llm"   # llm | none
    max_concurrency: int = 2
    run_id: str = ""
    # 指定文本 provider（默认走降级链，第一个能用即用）
    text_config_id: Optional[int] = None
    # 手工分镜（给了就跳过 LLM，便于复现与调试）
    shots: list[LeadShot] = field(default_factory=list)


@dataclass
class LeadVideoResult:
    ok: bool
    run_id: str
    out_dir: Path
    files: dict[str, Path] = field(default_factory=dict)
    brief: Optional[LeadVideoBrief] = None
    captions: list[Caption] = field(default_factory=list)
    durations: dict[str, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.steps.append(msg)
        logger.info("[lead_video %s] %s", self.run_id, msg)


# ── 分镜规划 ──


def _extract_json_array(text: str) -> list[dict]:
    """从 LLM 输出里抠出 JSON 数组。容忍 markdown 代码块和前后废话。"""
    raw = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", raw, re.S)
    if fenced:
        raw = fenced.group(1).strip()
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        raise LeadPipelineError(
            f"LLM 未返回 JSON 数组，无法解析分镜。原始输出前 300 字：{text[:300]}"
        )
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError as exc:
        raise LeadPipelineError(f"分镜 JSON 解析失败: {exc}") from exc
    if not isinstance(data, list) or not data:
        raise LeadPipelineError("分镜 JSON 不是非空数组")
    return [d for d in data if isinstance(d, dict)]


def load_shots_from_run(out_dir: Path, *, duration_sec: int = 20) -> list[LeadShot]:
    """从已有 run 的 `shots.json` 还原分镜，用于**续跑复用**。

    为什么必须做：复用 run_id 会复用已生成的首帧图，但如果重新让 LLM 出分镜，
    新分镜的动作/字幕就和缓存图**对不上**（画面是一个人端碗，字幕说她转身走了）。
    所以续跑必须连分镜一起复用。
    """
    path = Path(out_dir) / "shots.json"
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(payload, list) or not payload:
        return []
    return shots_from_llm_payload(payload, duration_sec=duration_sec)


def shots_from_llm_payload(payload: list[dict], *, duration_sec: int) -> list[LeadShot]:
    """把 LLM 给的 dict 列表转成 LeadShot。

    关键：`action` 一律过 `normalize_action` 清洗 —— LLM 不会严格守提示词里的
    硬约束，直接 validate 会 raise，一次 raise 就杀掉整条片子。
    """
    per = max(3.0, duration_sec / max(1, len(payload)))
    shots: list[LeadShot] = []
    for i, item in enumerate(payload, start=1):
        side = str(item.get("side") or "右").strip()
        shots.append(
            LeadShot(
                index=int(item.get("index") or i),
                duration_sec=per,
                subject=str(item.get("subject") or "一位穿素色布衣的人物").strip(),
                location=str(item.get("location") or "院子里").strip(),
                action=normalize_action(str(item.get("action") or "")),
                narration=str(item.get("narration") or "").strip(),
                side="左" if side.startswith("左") else "右",
                prop=str(item.get("prop") or "").strip(),
                shot_type=str(item.get("shot_type") or "中景").strip(),
            )
        )
    return shots


async def _text_provider_chain(manager, *, config_id: Optional[int] = None) -> list:
    """文本 provider 降级链：指定的/默认的打头，其余按 priority 兜底。

    为什么需要：实测默认千问 token-plan 的**周配额会耗尽**
    （`429 insufficient_quota`），一条引流片卡在第一步就全废。
    项目里 TTS 已有同类降级链（`AIManager.get_tts_provider_chain`），文本侧补齐。
    """
    from sqlalchemy import select

    from ...models.task import AIConfig

    stmt = (
        select(AIConfig)
        .where(AIConfig.service_type == "text")
        .order_by(AIConfig.is_default.desc(), AIConfig.priority.asc(), AIConfig.id.asc())
    )
    configs = list((await manager.db.execute(stmt)).scalars().all())
    if config_id is not None:
        configs.sort(key=lambda c: 0 if c.id == config_id else 1)
    if not configs:
        raise LeadPipelineError("数据库里没有任何 text 类型的 AI 配置")
    return [manager._get_provider(c) for c in configs]


async def plan_shots(
    text_providers, options: LeadVideoOptions
) -> tuple[list[LeadShot], list[str]]:
    """用 LLM 出分镜，**逐 provider 降级**。返回 (shots, warnings)。"""
    warnings: list[str] = []
    user = (
        f"题材：{options.theme}\n"
        f"前 3 秒钩子：{options.hook}\n"
        + (f"风格补充：{options.style_note}\n" if options.style_note else "")
        + f"镜头数：{options.shot_count}\n"
        f"成片时长：约 {options.duration_sec} 秒\n"
        f"结尾引导语：{options.cta or '（无）'}\n\n"
        "请输出 JSON 数组。"
    )
    errors: list[str] = []
    for provider in text_providers:
        name = getattr(provider.config, "provider", "?")
        model = getattr(provider.config, "model", "")
        try:
            text = await provider.generate_text(
                system_prompt=SHOT_PLAN_SYSTEM, user_prompt=user, temperature=0.9
            )
            payload = _extract_json_array(text)
        except Exception as exc:
            errors.append(f"{name}/{model}: {str(exc)[:140]}")
            continue
        if errors:
            warnings.append(f"前置文本 provider 失败，已降级：{'；'.join(errors)}")
        if len(payload) > options.shot_count:
            warnings.append(
                f"LLM 给了 {len(payload)} 镜，超出要求 {options.shot_count} 镜，已截断"
            )
            payload = payload[: options.shot_count]
        shots = shots_from_llm_payload(payload, duration_sec=options.duration_sec)
        warnings.append(f"分镜由 {name}/{model} 生成")
        return shots, warnings
    raise LeadPipelineError(
        "所有文本 provider 都失败：" + "；".join(errors)
    )


# ── 单镜渲染 ──


async def _download(url: str, dest: Path) -> Path:
    import httpx

    dest.parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("/storage/"):
        raise LeadPipelineError("本地 /storage 路径不该走下载，请检查调用")
    async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
    if dest.stat().st_size < 1024:
        raise LeadPipelineError(f"下载的素材过小（{dest.stat().st_size}B）: {url[:80]}")
    return dest


async def _poll_video(provider, query_id: str) -> dict:
    last = ""
    for attempt in range(POLL_MAX_ATTEMPTS):
        try:
            result = await check_video_task_throttled(provider, query_id)
        except Exception as exc:  # 限流/网络抖动不该直接判死
            last = str(exc)[:160]
            await asyncio.sleep(POLL_INTERVAL)
            continue
        status = str(result.get("status") or "").lower()
        if status == "succeeded":
            return result
        if status == "failed":
            raw = result.get("raw") or {}
            raise LeadPipelineError(
                str(raw.get("error") or raw.get("message") or "图生视频失败")
            )
        last = status or "unknown"
        await asyncio.sleep(POLL_INTERVAL)
    raise LeadPipelineError(f"图生视频轮询超时（最后状态 {last}）")


async def _first_frame_image(
    image_provider, shot: LeadShot, brief: LeadVideoBrief, out_dir: Path
) -> Path:
    prompt = build_first_frame_prompt(shot, brief)
    (out_dir / f"shot_{shot.index:02d}_first_frame_prompt.txt").write_text(
        prompt + "\n\n--- negative ---\n" + build_negative_prompt(), encoding="utf-8"
    )
    # 复用已生成的首帧图：重跑/续跑时不必再烧一次生图额度
    # （Agnes 免费额度限流是常态，一次重试白烧 4 张图很浪费）
    cached = out_dir / f"shot_{shot.index:02d}_first_frame.png"
    if cached.exists() and cached.stat().st_size > 50_000:
        logger.info("[lead] 第 %d 镜复用已有首帧图 %s", shot.index, cached.name)
        return cached

    urls = await image_provider.generate_image(
        prompt=prompt,
        size="1088x1920",
        n=1,
        reference_images=None,
    )
    if not urls:
        raise LeadPipelineError("生图未返回 URL")
    url = urls[0]
    dest = out_dir / f"shot_{shot.index:02d}_first_frame.png"
    if url.startswith("/storage/"):
        from ...config import STORAGE_DIR

        src = STORAGE_DIR / url.removeprefix("/storage/")
        if not src.exists():
            raise LeadPipelineError(f"生图返回的本地路径不存在: {src}")
        shutil.copyfile(src, dest)
    else:
        await _download(url, dest)
    return dest


# i2v 提交遇限流时的退避序列（Agnes 免费额度限流是常态：
# "您已达到免费用户的 API 速率限制"）。provider 内部只退避 15/30/45s，不够。
I2V_SUBMIT_ATTEMPTS = 4
I2V_RETRY_BACKOFF = (30.0, 90.0, 180.0)
_RATE_LIMIT_HINTS = ("429", "rate limit", "rate_limit", "速率限制", "限流", "too many")


def _is_rate_limited(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(hint.lower() in msg for hint in _RATE_LIMIT_HINTS)


async def _submit_i2v(
    video_provider, prompt: str, image_path: Path, shot_index: int
) -> dict:
    """提交 i2v 任务，遇限流按 I2V_RETRY_BACKOFF 退避重试。"""
    last: Exception | None = None
    for attempt in range(I2V_SUBMIT_ATTEMPTS):
        try:
            return await video_provider.generate_video(
                prompt=prompt, image_url=str(image_path)
            )
        except Exception as exc:
            last = exc
            if not _is_rate_limited(exc) or attempt == I2V_SUBMIT_ATTEMPTS - 1:
                raise
            wait = I2V_RETRY_BACKOFF[min(attempt, len(I2V_RETRY_BACKOFF) - 1)]
            logger.warning(
                "[lead] 第 %d 镜提交被限流，%.0fs 后重试（%d/%d）",
                shot_index, wait, attempt + 1, I2V_SUBMIT_ATTEMPTS,
            )
            await asyncio.sleep(wait)
    raise last if last else LeadPipelineError("i2v 提交失败")


async def _clip_from_image(
    video_provider, shot: LeadShot, brief: LeadVideoBrief,
    image_path: Path, out_dir: Path,
) -> Path:
    prompt = build_i2v_prompt(shot, brief)
    (out_dir / f"shot_{shot.index:02d}_i2v_prompt.txt").write_text(prompt, encoding="utf-8")
    result = await _submit_i2v(video_provider, prompt, image_path, shot.index)
    query_id = video_query_id(result)
    video_url = result.get("video_url") or result.get("url")
    if query_id and not video_url:
        polled = await _poll_video(video_provider, query_id)
        video_url = (
            polled.get("video_url")
            or polled.get("url")
            or (polled.get("data") or {}).get("url")
        )
    if not video_url:
        raise LeadPipelineError("图生视频未返回 URL")
    dest = out_dir / f"shot_{shot.index:02d}_clip.mp4"
    await _download(video_url, dest)
    return dest


async def _concat_clips(clips: list[Path], out_path: Path, work: Path) -> Path:
    """拼接。统一重编码（各段时基/参数可能不同，-c copy 会花屏）。"""
    if not clips:
        raise LeadPipelineError("没有可拼接的片段")
    if len(clips) == 1:
        shutil.copyfile(clips[0], out_path)
        return out_path

    # 目标统一到 1080x1920@24fps，避免 concat demuxer 的时基错位
    norm: list[Path] = []
    for i, clip in enumerate(clips, start=1):
        target = work / f"norm_{i:02d}.mp4"
        await run_ffmpeg([
            "-i", str(clip),
            "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
                   "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,fps=24",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-an", "-pix_fmt", "yuv420p", str(target),
        ])
        norm.append(target)

    listing = work / "concat_list.txt"
    listing.write_text(
        "".join(f"file '{p.resolve()}'\n" for p in norm), encoding="utf-8"
    )
    await run_ffmpeg([
        "-f", "concat", "-safe", "0", "-i", str(listing),
        "-c", "copy", str(out_path),
    ])
    return out_path


# ── 主流程 ──


async def generate_lead_video(
    session: AsyncSession,
    options: LeadVideoOptions,
    *,
    storage_dir: Optional[Path] = None,
) -> LeadVideoResult:
    """跑一条引流片。返回结果对象（含所有产物路径与 warning）。"""
    from ...config import STORAGE_DIR

    root = Path(storage_dir) if storage_dir else STORAGE_DIR
    run_id = options.run_id or time.strftime("%Y%m%d_%H%M%S")
    out_dir = root / "lead" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    result = LeadVideoResult(ok=False, run_id=run_id, out_dir=out_dir)

    brief = LeadVideoBrief(
        theme=options.theme,
        hook=options.hook,
        film_preset=options.film_preset,
        aspect="9:16",
        duration_sec=options.duration_sec,
        shot_count=options.shot_count,
        cta=options.cta,
        style_note=options.style_note,
    )

    manager = AIManager(session)

    # 1) 分镜
    shots = list(options.shots)
    if not shots:
        result.note("1/5 LLM 生成分镜（带 provider 降级链）…")
        chain = await _text_provider_chain(manager, config_id=options.text_config_id)
        shots, warns = await plan_shots(chain, options)
        result.warnings.extend(warns)
    else:
        result.note("1/5 使用手工分镜（跳过 LLM）")
    brief.shots = shots
    validate_brief(brief)
    result.brief = brief
    result.note(f"     分镜 {len(shots)} 镜：{[s.action[:14] for s in shots]}")
    (out_dir / "shots.json").write_text(
        json.dumps(
            [
                {
                    "index": s.index, "subject": s.subject, "location": s.location,
                    "action": s.action, "narration": s.narration, "side": s.side,
                    "prop": s.prop, "shot_type": s.shot_type,
                    "first_frame_prompt": build_first_frame_prompt(s, brief),
                    "i2v_prompt": build_i2v_prompt(s, brief),
                }
                for s in shots
            ],
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )

    # 2+3) 生图 + i2v（受限并发）
    result.note(f"2/5+3/5 生首帧 + 图生视频（并发 {options.max_concurrency}）…")
    image_provider = await manager.get_image_provider()
    video_provider = await manager.get_video_provider()
    sem = asyncio.Semaphore(max(1, options.max_concurrency))

    async def one(shot: LeadShot) -> tuple[int, Optional[Path], str]:
        async with sem:
            t0 = time.time()
            try:
                img = await _first_frame_image(image_provider, shot, brief, out_dir)
                clip = await _clip_from_image(video_provider, shot, brief, img, out_dir)
                return shot.index, clip, f"第 {shot.index} 镜 {time.time()-t0:.0f}s"
            except Exception as exc:
                return shot.index, None, f"第 {shot.index} 镜失败: {str(exc)[:200]}"

    gathered = await asyncio.gather(*(one(s) for s in shots))
    clips: list[Path] = []
    kept_shots: list[LeadShot] = []
    for idx, clip, msg in sorted(gathered):
        result.note(f"     {msg}")
        if clip is None:
            result.warnings.append(msg)
        else:
            clips.append(clip)
            kept_shots.append(next(s for s in shots if s.index == idx))
    if not clips:
        raise LeadPipelineError("所有镜头都失败了：" + "；".join(result.warnings))

    # 4) 拼接
    result.note("4/5 拼接…")
    merged = await _concat_clips(clips, out_dir / "merged.mp4", out_dir)
    result.durations["merged"] = await probe_duration(merged)
    result.files["merged"] = merged

    # 5a) 影视化
    result.note(f"5/5 影视化（{options.film_preset}）…")
    graded = await apply_film_grade(
        merged, out_dir / "graded.mp4", preset=options.film_preset
    )
    result.durations["graded"] = await probe_duration(graded)
    result.files["graded"] = graded

    # 5b) 字幕
    # 只用**成功出片**的镜头派生字幕：失败的镜头没有对应画面，
    # 若把它的字幕也排进去，字幕会盖在后面镜头的画面上（字幕与画面错配）。
    total = result.durations["graded"]
    captions = plan_captions(kept_shots, options.cta, total)
    if captions:
        final = await burn_captions(
            graded, out_dir / "final_captions.mp4", captions,
            style=options.caption_style, work_dir=out_dir / "caption_pngs",
        )
        result.captions = captions
    else:
        final = out_dir / "final_no_captions.mp4"
        shutil.copyfile(graded, final)
        result.warnings.append("没有旁白文本，成片无字幕")

    result.durations["final"] = await probe_duration(final)
    result.files["final"] = final
    result.ok = True
    result.note(
        f"完成：{result.durations['final']:.1f}s / {final.stat().st_size/1024/1024:.2f} MB"
    )
    return result


def plan_captions(
    shots: list[LeadShot],
    cta: str,
    total: float,
    *,
    clip_seconds: float = I2V_CLIP_SECONDS,
) -> list[Caption]:
    """从**已成功出片**的分镜派生字幕时间轴，并追加结尾 CTA。

    时间轴按固定镜长（i2v 固定 121 帧 ≈ 5.04s）逐镜推进，最后收敛到成片实际时长。
    传进来的 shots 必须是真正拼进片子的那些 —— 失败镜头的字幕会造成字幕/画面错配。
    """
    raw: list[Caption] = []
    cursor = 0.0
    for shot in shots:
        text = (shot.narration or "").strip()
        if text:
            raw.append(Caption(text, cursor, cursor + clip_seconds))
        cursor += clip_seconds
    if (cta or "").strip():
        raw.append(Caption(cta.strip(), cursor, cursor + 3.0))
    return _clamp_captions(raw, total)


def _clamp_captions(captions: list[Caption], total: float) -> list[Caption]:
    """把字幕时间轴收敛到成片实际时长内。

    语义：**尊重原始 start**（静音镜头留下的空隙必须保留，否则后面所有字幕
    都会提前，与画面错配），只做三件事：
      - start 晚于片尾的丢弃
      - end 超出片尾的截断
      - 与上一条重叠的顺延（防叠字）
    """
    out: list[Caption] = []
    prev_end = 0.0
    for cap in captions:
        if cap.start >= total - 0.5:
            break
        start = max(cap.start, prev_end)
        end = min(cap.end, total)
        if end - start < 0.5:
            continue
        out.append(Caption(cap.text, start, end))
        prev_end = end
    return out


__all__ = [
    "I2V_CLIP_SECONDS",
    "LeadPipelineError",
    "LeadVideoOptions",
    "LeadVideoResult",
    "generate_lead_video",
    "plan_captions",
    "plan_shots",
    "shots_from_llm_payload",
]
