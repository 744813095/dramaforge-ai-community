"""Rendering helpers for 16:9 AI knowledge videos."""

from __future__ import annotations

import inspect
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
from PIL import Image, ImageDraw, ImageFont

from ...config import STORAGE_DIR
from ..production.contracts import CaptionEvidence
from ..media.audio import make_silence
from ..media.bgm import mix_bgm_for_genre
from ..media.ffmpeg import ffmpeg_has_filter, has_audio_stream, probe_duration, run_ffmpeg
from ..media.publish_composer import PublishComposeError, PublishSpec, finalize_publish_media
from ..media.subtitles import caption_for_subtitle, srt_timestamp, subtitles_vf_filter
from ..media.transitions import concat_with_transitions
from .content import enrich_ppt_shot
from .html_slide import build_ending_slide, render_html_slide_image
from .local_tts import build_local_tts_provider
from .speech import humanize_host_narration, tts_kwargs_for_host, tts_tempo_for_host


CARD_SIZE = (1920, 1080)
PAGE_INTERNAL_XFADE = 0.3
PAGE_TURN_XFADE = 0.5
MIN_STEP_HOLD = 1.2


def prepare_ppt_shots(shots: list[dict]) -> list[dict]:
    prepared = [enrich_ppt_shot(dict(shot), index=index) for index, shot in enumerate(shots)]
    if not (prepared and prepared[-1].get("is_ending")):
        ending = enrich_ppt_shot(build_ending_slide(len(prepared)), index=len(prepared))
        prepared.append(ending)
    total = len(prepared)
    for index, shot in enumerate(prepared, start=1):
        shot["shot_number"] = index
        shot["total_slides"] = total
    return prepared


def motion_for_ppt_slide(shot: Optional[dict] = None) -> dict:
    """PPT-style AI videos prioritize full-slide readability over camera movement."""
    return {"type": "still"}


async def render_ppt_slide_clip(
    image_path: Path,
    duration: float,
    out_path: Path,
    size: tuple[int, int] = CARD_SIZE,
) -> Path:
    """Render one full-slide still image as a PPT-style video clip."""
    if duration <= 0:
        raise ValueError("duration 必须为正")
    width, height = size
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=white,setsar=1,"
        f"format=yuv420p"
    )
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    await run_ffmpeg(
        [
            "-loop", "1", "-i", str(image_path),
            "-vf", vf, "-t", f"{duration:.3f}", "-r", "30",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out_path),
        ]
    )
    return out_path


def storage_url(path: Path) -> str:
    resolved = Path(path)
    try:
        relative = resolved.resolve().relative_to(STORAGE_DIR.resolve())
    except Exception:
        return str(path)
    return f"/storage/{relative.as_posix()}"


def render_info_card(
    shot: dict,
    out_path: Path,
    size: tuple[int, int] = CARD_SIZE,
    *,
    reveal_step: Optional[int] = None,
) -> Path:
    """Render a readable local 16:9 fallback card for one knowledge-video shot."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    width, height = size
    image = Image.new("RGB", size, "#f6f8fb")
    draw = ImageDraw.Draw(image)

    for y in range(height):
        ratio = y / max(height - 1, 1)
        r = int(246 - ratio * 10)
        g = int(248 - ratio * 18)
        b = int(251 - ratio * 28)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    accent = "#1f6feb"
    ink = "#101828"
    muted = "#475467"
    draw.rectangle([0, 0, width, 18], fill=accent)
    draw.rounded_rectangle([96, 94, 340, 144], radius=12, fill="#e8f1ff")
    draw.text((122, 105), "AI KNOWLEDGE", font=_font(26, bold=True), fill=accent)

    title = shot.get("title") or "AI 知识视频"
    on_screen = shot.get("on_screen_text") or shot.get("narration") or ""
    narration = shot.get("narration") or ""
    bullets = [str(b).strip() for b in (shot.get("bullets") or []) if str(b).strip()][:3]
    if reveal_step is None:
        step = len(bullets)
    else:
        step = max(0, min(int(reveal_step), len(bullets)))

    y = 208
    for line in _wrap_text(str(title), 17)[:3]:
        draw.text((120, y), line, font=_font(72, bold=True), fill=ink)
        y += 88

    y += 28
    for line in _wrap_text(str(on_screen), 25)[:3]:
        draw.text((124, y), line, font=_font(46, bold=True), fill=accent)
        y += 62

    if bullets:
        y = max(y + 36, 560)
        for index, bullet in enumerate(bullets, start=1):
            visible = index <= step
            color = accent if index == step else (ink if visible else "#98a2b3")
            prefix = f"{index:02}  "
            label = bullet if visible else "···"
            draw.text((124, y), prefix + label, font=_font(36, bold=visible), fill=color)
            y += 52
    else:
        y = max(y + 44, 720)
        for line in _wrap_text(str(narration), 34)[:3]:
            draw.text((124, y), line, font=_font(34), fill=muted)
            y += 48

    draw.rounded_rectangle([1460, 760, 1808, 940], radius=28, outline="#c9d7ef", width=3)
    draw.text((1506, 812), "16:9", font=_font(58, bold=True), fill=accent)
    draw.text((1508, 884), "横屏发布", font=_font(30), fill=muted)
    image.save(out_path)
    return out_path


def write_ai_video_srt(shots: list[dict], out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    cursor = 0.0
    index = 1
    for shot in shots:
        duration = max(0.1, float(shot.get("duration") or 0))
        text = caption_for_subtitle(shot.get("narration") or shot.get("dialogue") or "", max_chars=46)
        if text:
            lines.extend(
                [
                    str(index),
                    f"{srt_timestamp(cursor)} --> {srt_timestamp(cursor + duration)}",
                    text,
                    "",
                ]
            )
            index += 1
        cursor += duration
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


async def download_or_copy_image(url: str, out_path: Path) -> Optional[Path]:
    source = (url or "").strip()
    if not source:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if source.startswith("/storage/"):
        local = STORAGE_DIR / source.removeprefix("/storage/")
        if local.exists():
            shutil.copyfile(local, out_path)
            return out_path
        return None
    if source.startswith("http://") or source.startswith("https://"):
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            response = await client.get(source)
            response.raise_for_status()
            out_path.write_bytes(response.content)
        return out_path
    local = Path(source)
    if local.exists():
        shutil.copyfile(local, out_path)
        return out_path
    return None


async def compose_ai_video(
    shots: list[dict],
    out_path: Path,
    work_dir: Path,
    *,
    tts_provider: Any = None,
    burn_subtitles: bool = True,
    include_bgm: bool = True,
    size: tuple[int, int] = CARD_SIZE,
    genre: str = "AI 知识",
    progress_callback: Optional[Callable[[str, int], None]] = None,
    publish_mode: bool = False,
) -> dict:
    if not shots:
        raise ValueError("shots 为空")

    out_path = Path(out_path)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    render_shots = prepare_ppt_shots(shots)
    clip_paths: list[Path] = []
    durations: list[float] = []
    build_step_counts: list[int] = []
    page_transitions: list[str] = []
    warnings: list[str] = []
    active_tts_provider = tts_provider
    tts_failed_over = False
    can_burn = (
        burn_subtitles
        and not publish_mode
        and await ffmpeg_has_filter("subtitles")
    )
    caption_cues: list[dict] = []
    artifact_dependencies: list[dict] = []
    caption_cursor = 0.0

    def report(current: str, progress: int) -> None:
        if progress_callback is not None:
            progress_callback(current, progress)

    total_pages = len(render_shots)
    for index, shot in enumerate(render_shots):
        page_progress = int(100 * index / max(total_pages, 1))
        report(f"合成口播并渲染第 {index + 1}/{total_pages} 页动画", page_progress)

        planned = max(4.0, float(shot.get("duration") or 8.0))
        narration = (shot.get("narration") or "").strip()
        if publish_mode and not narration and shot.get("is_ending"):
            narration = (shot.get("on_screen_text") or "").strip()
        spoken_narration = humanize_host_narration(narration) if narration else ""
        if spoken_narration:
            shot["narration"] = spoken_narration
        shot = enrich_ppt_shot(shot, index=index)
        render_shots[index] = shot
        steps = list(shot.get("build_steps") or [{"reveal": 0, "narration_slice": spoken_narration}])
        if shot.get("is_ending") and not spoken_narration:
            steps = [{"reveal": len(shot.get("bullets") or []), "narration_slice": ""}]

        audio_path = work_dir / f"audio_{index:02}.m4a"
        voice_duration = planned
        if publish_mode and active_tts_provider is None and spoken_narration:
            if not tts_failed_over:
                active_tts_provider = await build_local_tts_provider()
                tts_failed_over = True
            if active_tts_provider is None:
                raise PublishComposeError("audio.missing", "发布模式缺少可用配音")
        if active_tts_provider is not None and spoken_narration:
            try:
                paced_audio = await _tts_page_audio(
                    active_tts_provider,
                    spoken_narration,
                    work_dir,
                    index,
                )
                voice_duration = max(planned, await probe_duration(paced_audio))
                await _pad_audio(paced_audio, audio_path, voice_duration)
            except Exception as exc:
                active_tts_provider, tts_failed_over = await _failover_tts(
                    active_tts_provider,
                    tts_failed_over,
                    warnings,
                    exc,
                    public_errors=publish_mode,
                )
                if active_tts_provider is not None and spoken_narration:
                    try:
                        paced_audio = await _tts_page_audio(
                            active_tts_provider,
                            spoken_narration,
                            work_dir,
                            index,
                            prefix="tts_fallback",
                        )
                        voice_duration = max(planned, await probe_duration(paced_audio))
                        await _pad_audio(paced_audio, audio_path, voice_duration)
                    except Exception as fallback_exc:
                        if publish_mode:
                            raise PublishComposeError(
                                "audio.missing", "发布模式缺少可用配音"
                            ) from None
                        warnings.append(
                            f"第 {index + 1} 页 TTS 兜底失败，已使用静音：{str(fallback_exc)[:80]}"
                        )
                        await make_silence(voice_duration, audio_path)
                else:
                    if publish_mode and spoken_narration:
                        raise PublishComposeError(
                            "audio.missing", "发布模式缺少可用配音"
                        )
                    await make_silence(voice_duration, audio_path)
        else:
            if publish_mode and spoken_narration:
                raise PublishComposeError("audio.missing", "发布模式缺少可用配音")
            await make_silence(voice_duration, audio_path)

        holds = _allocate_step_holds(steps, voice_duration)
        visual_clips: list[Path] = []
        for step_index, (step, hold) in enumerate(zip(steps, holds)):
            reveal = int(step.get("reveal", step_index))
            image_path = await _ensure_shot_image(
                shot,
                work_dir,
                index,
                size,
                warnings,
                reveal_step=reveal,
                step_index=step_index,
                **({"public_errors": True} if publish_mode else {}),
            )
            visual_clip = work_dir / f"visual_{index:02}_{step_index:02}.mp4"
            await render_ppt_slide_clip(image_path, hold, visual_clip, size=size)
            visual_clips.append(visual_clip)

        page_visual = work_dir / f"page_visual_{index:02}.mp4"
        if len(visual_clips) == 1:
            shutil.copyfile(visual_clips[0], page_visual)
        else:
            await concat_with_transitions(
                visual_clips,
                page_visual,
                transition_durations=[PAGE_INTERNAL_XFADE] * (len(visual_clips) - 1),
                transition_names=["fade"] * (len(visual_clips) - 1),
                default_transition="fade",
                audio_mode="none",
            )

        aligned_visual = work_dir / f"page_visual_aligned_{index:02}.mp4"
        await _fit_visual_duration(page_visual, aligned_visual, voice_duration)
        page_visual = aligned_visual

        subtitle_path = None
        if can_burn and (spoken_narration or any(step.get("narration_slice") for step in steps)):
            subtitle_path = work_dir / f"shot_{index:02}.srt"
            _write_step_srt(steps, holds, subtitle_path, fallback=spoken_narration)

        shot_clip = work_dir / f"shot_{index:02}.mp4"
        await _mux_visual_audio(page_visual, audio_path, shot_clip, subtitle_path)
        clip_paths.append(shot_clip)
        shot["duration"] = round(voice_duration, 3)
        durations.append(voice_duration)
        build_step_counts.append(len(steps))
        artifact_dependencies.extend([
            {"kind": "shot_image", "shot_id": str(index + 1), "path": str(image_path)},
            {"kind": "tts_audio", "shot_id": str(index + 1), "path": str(audio_path)},
        ])
        if spoken_narration:
            caption_cues.append({"start": caption_cursor, "end": caption_cursor + voice_duration,
                                 "text": caption_for_subtitle(spoken_narration, max_chars=46)})
        caption_cursor += voice_duration
        if index < total_pages - 1:
            page_transitions.append(str(shot.get("transition") or "fade"))

    report("翻页合成整片", 92)
    merged = work_dir / "merged.mp4"
    if len(clip_paths) == 1:
        shutil.copyfile(clip_paths[0], merged)
    else:
        await concat_with_transitions(
            clip_paths,
            merged,
            transition_durations=[PAGE_TURN_XFADE] * (len(clip_paths) - 1),
            transition_names=page_transitions or ["fade"] * (len(clip_paths) - 1),
            default_transition="fade",
            audio_mode="auto",
        )

    final = merged
    if include_bgm and await has_audio_stream(merged):
        report("混合背景音乐", 96)
        with_bgm = work_dir / "with_bgm.mp4"
        await mix_bgm_for_genre(merged, with_bgm, genre=genre)
        final = with_bgm

    srt_path = out_path.with_suffix(".srt")
    write_ai_video_srt(render_shots, srt_path)

    if publish_mode and burn_subtitles:
        caption_evidence = await finalize_publish_media(
            final,
            out_path,
            srt_path,
            caption_cues,
            PublishSpec(domain="knowledge_video", width=size[0], height=size[1]),
        )
    else:
        shutil.copyfile(final, out_path)
        spoken_duration = sum(
            max(0.0, float(cue["end"]) - float(cue["start"]))
            for cue in caption_cues
        )
        caption_evidence = CaptionEvidence(
            burned=bool(can_burn and not publish_mode),
            spoken_duration=spoken_duration,
            covered_duration=spoken_duration,
            safe_region_ok=bool(can_burn and not publish_mode),
            cue_count=len(caption_cues),
        )

    if srt_path.is_file():
        artifact_dependencies.append(
            {"kind": "caption_manifest", "path": str(srt_path)}
        )
    evidence_manifest = getattr(caption_evidence, "manifest_path", None)
    if evidence_manifest and Path(evidence_manifest).is_file():
        artifact_dependencies.append(
            {"kind": "caption_evidence", "path": str(evidence_manifest)}
        )

    return {
        "video_path": out_path,
        "srt_path": srt_path,
        "shot_durations": durations,
        "slide_mode": "ppt_animated",
        "slide_count": len(render_shots),
        "build_step_counts": build_step_counts,
        "burned_subtitles": caption_evidence.burned,
        "caption_evidence": caption_evidence.model_dump(mode="json"),
        "included_bgm": include_bgm,
        "has_audio": await has_audio_stream(out_path),
        "warnings": warnings,
        "artifact_dependencies": artifact_dependencies,
    }


def _allocate_step_holds(steps: list[dict], total_duration: float) -> list[float]:
    if not steps:
        return [max(MIN_STEP_HOLD, total_duration)]
    weights = []
    for step in steps:
        text = str(step.get("narration_slice") or "").strip()
        weights.append(max(len(text), 8))
    weight_sum = sum(weights) or len(steps)
    # Compensate for page-internal xfade shortening so final visual ≈ total_duration.
    xfade_budget = PAGE_INTERNAL_XFADE * max(0, len(steps) - 1)
    hold_budget = max(total_duration + xfade_budget, MIN_STEP_HOLD * len(steps))
    holds = [max(MIN_STEP_HOLD, hold_budget * (w / weight_sum)) for w in weights]
    scale = hold_budget / sum(holds)
    return [round(h * scale, 3) for h in holds]


async def _tts_page_audio(
    tts_provider: Any,
    spoken_narration: str,
    work_dir: Path,
    index: int,
    *,
    prefix: str = "tts",
) -> Path:
    raw_audio = work_dir / f"{prefix}_{index:02}.m4a"
    await _synthesize_host_speech(tts_provider, spoken_narration, raw_audio)
    paced_audio = work_dir / f"{prefix}_paced_{index:02}.m4a"
    await _apply_tts_tempo(raw_audio, paced_audio, tts_tempo_for_host())
    return paced_audio


async def _failover_tts(
    active_tts_provider: Any,
    tts_failed_over: bool,
    warnings: list[str],
    exc: Exception,
    *,
    public_errors: bool = False,
) -> tuple[Any, bool]:
    if tts_failed_over:
        return active_tts_provider, True
    local_tts_provider = await build_local_tts_provider()
    detail = "。" if public_errors else f"：{str(exc)[:80]}"
    if local_tts_provider is not None:
        warnings.append("配置的 TTS 服务不可用，已切换本机离线语音" + detail)
        return local_tts_provider, True
    warnings.append(
        "配置的 TTS 服务不可用，且本机离线语音不可用，将使用静音" + detail
    )
    return None, True


def _write_step_srt(
    steps: list[dict],
    holds: list[float],
    out_path: Path,
    *,
    fallback: str = "",
) -> Path:
    lines: list[str] = []
    cursor = 0.0
    index = 1
    for step, hold in zip(steps, holds):
        text = caption_for_subtitle(
            str(step.get("narration_slice") or fallback or ""),
            max_chars=46,
        )
        if text:
            lines.extend(
                [
                    str(index),
                    f"{srt_timestamp(cursor)} --> {srt_timestamp(cursor + hold)}",
                    text,
                    "",
                ]
            )
            index += 1
        cursor += hold
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


async def _fit_visual_duration(input_path: Path, out_path: Path, duration: float) -> Path:
    """Trim or freeze-last-frame pad a visual clip to an exact duration."""
    current = await probe_duration(input_path)
    out_path = Path(out_path)
    if current >= duration - 0.02:
        await run_ffmpeg([
            "-i", str(input_path),
            "-t", f"{duration:.3f}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-an",
            str(out_path),
        ])
        return out_path
    pad = max(0.05, duration - current)
    await run_ffmpeg([
        "-i", str(input_path),
        "-vf", f"tpad=stop_mode=clone:stop_duration={pad:.3f}",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-an",
        str(out_path),
    ])
    return out_path


async def _ensure_shot_image(
    shot: dict,
    work_dir: Path,
    index: int,
    size: tuple[int, int],
    warnings: Optional[list[str]] = None,
    *,
    reveal_step: Optional[int] = None,
    step_index: int = 0,
    public_errors: bool = False,
) -> Path:
    suffix = f"{index:02}" if reveal_step is None else f"{index:02}_{step_index:02}"
    if shot.get("renderer_id") not in {None, "html_slide", "slide"} and shot.get("image_path"):
        rendered = Path(shot["image_path"])
        if rendered.is_file():
            return rendered
    try:
        slide = await render_html_slide_image(
            shot,
            work_dir / f"slide_{suffix}.png",
            slide_number=index + 1,
            total_slides=int(shot.get("total_slides") or 0) or 1,
            size=size,
            reveal_step=reveal_step,
        )
        shot["image_path"] = str(slide)
        shot["image_source"] = "html_slide"
        return slide
    except Exception as exc:
        shot["html_slide_error"] = (
            "render.failed" if public_errors else str(exc)[:160]
        )
        if warnings is not None:
            warnings.append(
                f"第 {index + 1} 页 HTML/PPT 画面生成失败，已安全降级。"
                if public_errors
                else f"第 {index + 1} 页 HTML/PPT 画面生成失败，已降级：{str(exc)[:80]}"
            )

    existing = shot.get("image_path") or shot.get("image") or shot.get("image_url")
    copied = await download_or_copy_image(str(existing or ""), work_dir / f"image_{suffix}.png")
    if copied:
        shot["image_path"] = str(copied)
        return copied
    card = render_info_card(
        shot,
        work_dir / f"card_{suffix}.png",
        size=size,
        **({"reveal_step": reveal_step} if reveal_step is not None else {}),
    )
    shot["image_path"] = str(card)
    shot["image_source"] = "local_card"
    return card


async def _pad_audio(input_path: Path, out_path: Path, duration: float) -> Path:
    await run_ffmpeg([
        "-i", str(input_path),
        "-filter:a", "apad",
        "-t", f"{duration:.3f}",
        "-c:a", "aac",
        str(out_path),
    ])
    return out_path


async def _synthesize_host_speech(tts_provider: Any, text: str, out_path: Path) -> Path:
    kwargs = _supported_tts_kwargs(tts_provider)
    await tts_provider.synthesize_speech(text, str(out_path), **kwargs)
    return out_path


def _supported_tts_kwargs(tts_provider: Any) -> dict[str, str]:
    try:
        signature = inspect.signature(tts_provider.synthesize_speech)
    except (TypeError, ValueError):
        return tts_kwargs_for_host()

    parameters = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return tts_kwargs_for_host()

    host_kwargs = tts_kwargs_for_host()
    return {
        key: value
        for key, value in host_kwargs.items()
        if key in parameters
    }


async def _apply_tts_tempo(input_path: Path, out_path: Path, tempo: float) -> Path:
    tempo = max(0.5, min(2.0, float(tempo)))
    if abs(tempo - 1.0) < 0.01:
        shutil.copyfile(input_path, out_path)
        return out_path
    await run_ffmpeg([
        "-i", str(input_path),
        "-filter:a", f"atempo={tempo:.3f}",
        "-c:a", "aac",
        str(out_path),
    ])
    return out_path


async def _mux_visual_audio(
    visual_clip: Path,
    audio_path: Path,
    out_path: Path,
    subtitle_path: Optional[Path],
) -> Path:
    args = ["-i", str(visual_clip), "-i", str(audio_path)]
    if subtitle_path is not None:
        args += ["-vf", subtitles_vf_filter(subtitle_path, margin_v=58)]
    args += [
        "-map", "0:v:0", "-map", "1:a:0", "-shortest",
        "-c:v", "libx264", "-c:a", "aac",
        "-ar", "44100", "-ac", "2",
        "-pix_fmt", "yuv420p", str(out_path),
    ]
    await run_ffmpeg(args)
    return out_path


def _font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if path and Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int) -> list[str]:
    value = " ".join((text or "").split())
    if not value:
        return []
    lines: list[str] = []
    current = ""
    for char in value:
        current += char
        if len(current) >= max_chars:
            lines.append(current)
            current = ""
    if current:
        lines.append(current)
    return lines
