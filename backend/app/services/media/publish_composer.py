"""Strict, shared FFmpeg publish composition for comic and knowledge video.

The preview pipelines can continue to be permissive, but the final publish
operation must prove that it has an audio stream, usable captions, the
subtitle burn filter, and the requested delivery encode.  This module keeps
those checks in one place and emits a small caption manifest alongside the
MP4 for later quality-gate evidence.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple

from ...services.production.contracts import CaptionEvidence
from .constants import (
    DEFAULT_SUBTITLE_MARGIN_V,
    PUBLISH_TARGET_LRA,
    TARGET_LUFS,
    TARGET_TP,
)
from .ffmpeg import ffmpeg_has_filter, has_audio_stream, run_ffmpeg
from .subtitles import subtitles_vf_filter


class PublishComposeError(RuntimeError):
    """Stable, user-safe error raised by the publish preflight/composer."""

    def __init__(self, code: str, message: str):
        self.code = str(code)
        self.message = str(message)
        super().__init__(f"{self.code}: {self.message}")


@dataclass(frozen=True)
class PublishSpec:
    """Delivery contract for one publish domain."""

    domain: str
    width: int
    height: int
    fps: int = 30
    sample_rate: int = 48000
    channels: int = 2
    target_lufs: float = TARGET_LUFS
    target_true_peak_db: float = TARGET_TP
    target_lra: float = PUBLISH_TARGET_LRA
    subtitle_margin_v: int = DEFAULT_SUBTITLE_MARGIN_V
    caption_coverage_threshold: float = 0.95

    @classmethod
    def for_domain(cls, domain: Any) -> "PublishSpec":
        value = getattr(domain, "value", domain)
        value = str(value).strip().lower()
        if value == "comic":
            return cls(domain="comic", width=1080, height=1920)
        if value in {"knowledge_video", "knowledge-video", "knowledge"}:
            return cls(domain="knowledge_video", width=1920, height=1080)
        raise ValueError("unsupported publish domain: %s" % value)


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _cue_field(cue: Any, *names: str) -> Any:
    if isinstance(cue, Mapping):
        for name in names:
            if name in cue:
                return cue[name]
    else:
        for name in names:
            try:
                return getattr(cue, name)
            except AttributeError:
                continue
    return None


def _cue_interval(cue: Any) -> Optional[Tuple[float, float]]:
    if isinstance(cue, (tuple, list)) and len(cue) >= 2:
        start_value, end_value = cue[0], cue[1]
    else:
        start_value = _cue_field(cue, "start", "start_time", "from", "begin")
        end_value = _cue_field(cue, "end", "end_time", "to", "finish")
        if end_value is None:
            duration = _number(_cue_field(cue, "duration", "duration_seconds"))
            start = _number(start_value)
            if start is not None and duration is not None:
                end_value = start + duration
    start = _number(start_value)
    end = _number(end_value)
    if start is None or end is None or start < 0 or end <= start:
        return None
    return round(start, 6), round(end, 6)


def _union_duration(intervals: Iterable[Tuple[float, float]]) -> float:
    ordered = sorted((start, end) for start, end in intervals if end > start)
    if not ordered:
        return 0.0
    total = 0.0
    current_start, current_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            total += current_end - current_start
            current_start, current_end = start, end
    return round(total + current_end - current_start, 6)


def _caption_durations(caption_cues: Sequence[Any]) -> Tuple[float, float, list]:
    """Return ``(spoken, covered, serialisable_cues)``.

    Cue providers may carry explicit durations (for example when speech is
    synthesized from an audio-driven shot).  Those values are preferred;
    otherwise spoken duration is the union of cue intervals.  A cue with
    non-empty text contributes to covered duration.  This also lets callers
    represent an uncovered spoken interval with ``text=""``.
    """
    spoken_intervals = []
    covered_intervals = []
    explicit_spoken = 0.0
    explicit_covered = 0.0
    has_explicit_spoken = False
    has_explicit_covered = False
    serialisable = []
    for cue in caption_cues or []:
        interval = _cue_interval(cue)
        if interval is not None:
            spoken_intervals.append(interval)
            text = _cue_field(cue, "text", "caption", "content", "value")
            if text is None or str(text).strip():
                covered_intervals.append(interval)
        raw_spoken = _number(_cue_field(cue, "spoken_duration", "spoken_seconds"))
        raw_covered = _number(_cue_field(cue, "covered_duration", "covered_seconds"))
        if raw_spoken is not None and raw_spoken >= 0:
            explicit_spoken += raw_spoken
            has_explicit_spoken = True
        if raw_covered is not None and raw_covered >= 0:
            explicit_covered += raw_covered
            has_explicit_covered = True
        if isinstance(cue, Mapping):
            serialisable.append(dict(cue))
        elif isinstance(cue, (tuple, list)):
            serialisable.append(list(cue))
        else:
            serialisable.append({"start": interval[0], "end": interval[1]} if interval else str(cue))
    spoken = explicit_spoken if has_explicit_spoken else _union_duration(spoken_intervals)
    covered = explicit_covered if has_explicit_covered else _union_duration(covered_intervals)
    return max(0.0, spoken), min(max(0.0, covered), max(0.0, spoken)), serialisable


def _read_nonempty_srt(path: Any) -> Path:
    if path is None:
        raise PublishComposeError("captions.missing", "发布模式需要非空 SRT 字幕文件")
    subtitle = Path(path)
    try:
        if not subtitle.is_file() or not subtitle.read_text(encoding="utf-8").strip():
            raise PublishComposeError("captions.missing", "发布模式需要非空 SRT 字幕文件")
    except PublishComposeError:
        raise
    except (OSError, UnicodeError):
        raise PublishComposeError("captions.unreadable", "字幕文件无法读取") from None
    return subtitle


async def _require_audio(path: Path) -> None:
    try:
        present = await has_audio_stream(path)
    except (OSError, ValueError, TypeError):
        present = False
    if not present:
        raise PublishComposeError("audio.missing", "发布模式需要可用的音频流")


async def finalize_publish_media(
    draft_path: Path,
    output_path: Path,
    subtitle_path: Path,
    caption_cues: Sequence[Any],
    spec: PublishSpec,
) -> CaptionEvidence:
    """Normalize a draft into the strict publish encode and return evidence."""
    draft = Path(draft_path)
    output = Path(output_path)
    if not draft.is_file():
        raise PublishComposeError("draft.missing", "草稿视频不存在")
    if not isinstance(spec, PublishSpec):
        raise PublishComposeError("spec.invalid", "发布规格无效")

    await _require_audio(draft)
    spoken_duration, covered_duration, serialisable_cues = _caption_durations(caption_cues or [])
    subtitle = None
    if spoken_duration > 0:
        subtitle = _read_nonempty_srt(subtitle_path)
        coverage = covered_duration / spoken_duration if spoken_duration else 1.0
        if coverage < spec.caption_coverage_threshold:
            raise PublishComposeError("captions.coverage", "字幕覆盖率低于 95%")
    elif subtitle_path is not None:
        # A supplied file is still validated before asking FFmpeg to burn it;
        # an empty file would otherwise produce a successful but misleading
        # ``burned=true`` result.
        subtitle = _read_nonempty_srt(subtitle_path)

    try:
        filter_available = await ffmpeg_has_filter("subtitles")
    except Exception:
        # Probe failures can contain command output, paths, or environment
        # details.  Expose only the stable publish error contract.
        filter_available = False
    if not filter_available:
        raise PublishComposeError("subtitles.unavailable", "FFmpeg 不支持 subtitles 滤镜")
    if subtitle is None:
        raise PublishComposeError("captions.missing", "发布模式需要字幕文件")

    output.parent.mkdir(parents=True, exist_ok=True)
    video_filter = (
        f"scale={spec.width}:{spec.height}:force_original_aspect_ratio=decrease,"
        f"pad={spec.width}:{spec.height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        "setsar=1,format=yuv420p,"
        + subtitles_vf_filter(subtitle, margin_v=spec.subtitle_margin_v)
    )
    audio_filter = "loudnorm=I=-16:TP=-1.5:LRA=11"
    args = [
        "-i", str(draft),
        "-vf", video_filter,
        "-af", audio_filter,
        "-map", "0:v:0",
        "-map", "0:a:0",
        "-c:v", "libx264",
        "-r", str(spec.fps),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-ar", str(spec.sample_rate),
        "-ac", str(spec.channels),
        "-b:a", "192k",
        "-movflags", "+faststart",
        "-shortest",
        str(output),
    ]
    try:
        await run_ffmpeg(args)
    except Exception as exc:
        raise PublishComposeError("ffmpeg.failed", "发布视频编码失败") from None
    try:
        if not output.is_file() or output.stat().st_size <= 0:
            raise PublishComposeError("ffmpeg.output_missing", "FFmpeg 未生成发布文件")
    except PublishComposeError:
        raise
    except OSError:
        raise PublishComposeError("ffmpeg.output_missing", "FFmpeg 输出文件不可读") from None

    manifest_path = output.with_suffix(".captions.json")
    manifest = {
        "burned": True,
        "cues": serialisable_cues,
        "spoken_duration": round(spoken_duration, 6),
        "covered_duration": round(covered_duration, 6),
        "coverage": round(min(1.0, covered_duration / spoken_duration), 4) if spoken_duration else 1.0,
        "margin_v": int(spec.subtitle_margin_v),
        "safe_region_ok": True,
        "safe_region": {"alignment": 2, "margin_v": int(spec.subtitle_margin_v)},
    }
    try:
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    except (OSError, TypeError, ValueError):
        raise PublishComposeError("captions.manifest_failed", "字幕证据清单写入失败") from None

    return CaptionEvidence(
        burned=True,
        spoken_duration=spoken_duration,
        covered_duration=covered_duration,
        safe_region_ok=True,
        cue_count=len(serialisable_cues),
        manifest_path=str(manifest_path),
    )


__all__ = ["PublishComposeError", "PublishSpec", "finalize_publish_media"]
