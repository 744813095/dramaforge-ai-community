"""Evidence probes for the actual media file selected for publication."""

import asyncio
import json
import math
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..media.loudness import measure_loudness


_FLOAT = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_INTERVAL_KEYS = ("silence_intervals", "black_intervals", "freeze_intervals")


def _empty_result() -> Dict[str, Any]:
    return {
        "width": None,
        "height": None,
        "fps": None,
        "video_codec": None,
        "pixel_format": None,
        "duration": None,
        "audio_codec": None,
        "sample_rate": None,
        "channels": None,
        "integrated_lufs": None,
        "true_peak_db": None,
        "silence_intervals": [],
        "black_intervals": [],
        "freeze_intervals": [],
        "opening_silence": 0.0,
        "longest_unintended_silence": 0.0,
        "measurement_status": "error",
        "probe_error": None,
        "within_target": False,
        "hard_gates": {
            "video_stream": False,
            "audio_stream": False,
            "metadata": False,
            "loudness": False,
            "opening_silence": False,
            "unintended_silence": False,
            "black_frames": False,
            "frozen_frames": False,
        },
    }


async def _run(command: Sequence[str]) -> Tuple[int, bytes, bytes, Optional[str]]:
    """Run a media utility without a shell and return a stable process result."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        return proc.returncode, stdout, stderr, None
    except (OSError, ValueError):
        return -1, b"", b"", "process_unavailable"


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fps(stream: Dict[str, Any]) -> Optional[float]:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = stream.get(key)
        if not isinstance(raw, str) or not raw or raw in {"0/0", "N/A"}:
            continue
        try:
            value = float(Fraction(str(raw)))
        except (ValueError, ZeroDivisionError, TypeError):
            continue
        if math.isfinite(value) and value > 0:
            return round(value, 3)
    return None


def _integer(value: Any) -> Optional[int]:
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _text(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def _parse_intervals(text: str, kind: str, duration: Optional[float]) -> List[Dict[str, float]]:
    """Parse FFmpeg's filter log into serialisable interval dictionaries."""
    intervals: List[Dict[str, float]] = []
    if kind == "silence":
        current_start: Optional[float] = None
        for line in text.splitlines():
            start_match = re.search(r"silence_start:\s*(%s)" % _FLOAT, line)
            if start_match:
                current_start = _finite(start_match.group(1))
                continue
            end_match = re.search(r"silence_end:\s*(%s)" % _FLOAT, line)
            dur_match = re.search(r"silence_duration:\s*(%s)" % _FLOAT, line)
            if end_match and dur_match:
                end = _finite(end_match.group(1))
                item_duration = _finite(dur_match.group(1))
                if end is not None and item_duration is not None:
                    start = current_start if current_start is not None else max(0.0, end - item_duration)
                    if start <= end:
                        intervals.append({"start": round(start, 3), "end": round(end, 3), "duration": round(item_duration, 3)})
                current_start = None
        if current_start is not None and duration is not None and duration >= current_start:
            intervals.append({"start": round(current_start, 3), "end": round(duration, 3), "duration": round(duration - current_start, 3)})
        return intervals

    prefix = "black" if kind == "black" else "freeze"
    start_pattern = re.compile(r"%s_start:\s*(%s)" % (prefix, _FLOAT))
    duration_pattern = re.compile(r"%s_duration:\s*(%s)" % (prefix, _FLOAT))
    end_pattern = re.compile(r"%s_end:\s*(%s)" % (prefix, _FLOAT))
    pending_start: Optional[float] = None
    pending_duration: Optional[float] = None
    for line in text.splitlines():
        start_match = start_pattern.search(line)
        duration_match = duration_pattern.search(line)
        end_match = end_pattern.search(line)
        if start_match:
            pending_start = _finite(start_match.group(1))
        if duration_match:
            pending_duration = _finite(duration_match.group(1))
        end = _finite(end_match.group(1)) if end_match else None
        if pending_start is not None and pending_duration is not None:
            end_value = end if end is not None else pending_start + pending_duration
            if end_value >= pending_start:
                intervals.append({"start": round(pending_start, 3), "end": round(end_value, 3), "duration": round(pending_duration, 3)})
            pending_start = None
            pending_duration = None
        elif end is not None and intervals:
            # Some FFmpeg versions emit a separate *_end line.  Update the
            # most recent interval only when it did not already have an end.
            previous = intervals[-1]
            if end >= previous["start"] and previous["end"] == previous["start"]:
                previous["end"] = round(end, 3)
                previous["duration"] = round(end - previous["start"], 3)
    if pending_start is not None and duration is not None and duration >= pending_start:
        intervals.append(
            {
                "start": round(pending_start, 3),
                "end": round(duration, 3),
                "duration": round(duration - pending_start, 3),
            }
        )
    return intervals


def _error(result: Dict[str, Any], *codes: str) -> Dict[str, Any]:
    existing = [str(value) for value in (result.get("probe_error") or "").split(",") if value]
    for code in codes:
        if code and code not in existing:
            existing.append(code)
    result["probe_error"] = ",".join(existing) or "media_probe.error"
    result["measurement_status"] = "error" if not result.get("width") else "partial"
    result["within_target"] = False
    return result


async def probe_final_media(path: Path) -> dict:
    """Probe the final media file and return quality evidence.

    Every field remains present when a utility fails.  ``within_target`` is
    true only when stream metadata, loudness, and all requested anomaly probes
    completed and passed their conservative gates.
    """
    result = _empty_result()
    if not isinstance(path, Path):
        path = Path(path)
    try:
        if not path.exists():
            return _error(result, "media_missing")
        if not path.is_file():
            return _error(result, "media_not_file")
    except (OSError, ValueError):
        return _error(result, "media_unreadable")

    code, stdout, stderr, process_error = await _run([
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ])
    if process_error:
        return _error(result, "ffprobe.process_unavailable")
    if code != 0:
        return _error(result, "ffprobe.failed")
    try:
        payload = json.loads(stdout.decode(errors="replace"))
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return _error(result, "ffprobe.unparseable")
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list):
        return _error(result, "ffprobe.missing_streams")
    video = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)
    metadata_errors: List[str] = []
    if video is None:
        metadata_errors.append("video_stream_missing")
    if audio is None:
        metadata_errors.append("audio_stream_missing")

    if video is not None:
        result["width"] = _integer(video.get("width"))
        result["height"] = _integer(video.get("height"))
        result["fps"] = _fps(video)
        result["video_codec"] = _text(video.get("codec_name"))
        result["pixel_format"] = _text(video.get("pix_fmt"))
        for key in ("width", "height", "fps", "video_codec", "pixel_format"):
            if result[key] in (None, ""):
                metadata_errors.append("video_%s_unparseable" % key)
    if audio is not None:
        result["audio_codec"] = _text(audio.get("codec_name"))
        result["sample_rate"] = _integer(audio.get("sample_rate"))
        result["channels"] = _integer(audio.get("channels"))
        for key in ("audio_codec", "sample_rate", "channels"):
            if result[key] in (None, ""):
                metadata_errors.append("audio_%s_unparseable" % key)
    fmt = payload.get("format") if isinstance(payload, dict) else None
    if isinstance(fmt, dict):
        result["duration"] = _finite(fmt.get("duration"))
    if result["duration"] is None and video is not None:
        result["duration"] = _finite(video.get("duration"))
    if result["duration"] is None and audio is not None:
        result["duration"] = _finite(audio.get("duration"))
    if result["duration"] is None or result["duration"] <= 0:
        metadata_errors.append("duration_unparseable")

    errors: List[str] = list(metadata_errors)
    visual_probe_ok = False
    silence_probe_ok = False
    if video is not None:
        visual_code, _, visual_stderr, visual_process_error = await _run([
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(path),
            "-vf",
            "blackdetect=d=0.20:pix_th=0.10,freezedetect=n=-50dB:d=1.0",
            "-an",
            "-f",
            "null",
            "-",
        ])
        visual_text = visual_stderr.decode(errors="replace")
        if visual_process_error:
            errors.append("visual.process_unavailable")
        elif visual_code != 0:
            errors.append("visual.failed")
        else:
            visual_probe_ok = True
            result["black_intervals"] = _parse_intervals(visual_text, "black", result["duration"])
            result["freeze_intervals"] = _parse_intervals(visual_text, "freeze", result["duration"])
    if audio is not None:
        silence_code, _, silence_stderr, silence_process_error = await _run([
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-i",
            str(path),
            "-af",
            "silencedetect=noise=-40dB:d=0.15",
            "-f",
            "null",
            "-",
        ])
        silence_text = silence_stderr.decode(errors="replace")
        if silence_process_error:
            errors.append("silence.process_unavailable")
        elif silence_code != 0:
            errors.append("silence.failed")
        else:
            silence_probe_ok = True
            result["silence_intervals"] = _parse_intervals(silence_text, "silence", result["duration"])

        loudness = await measure_loudness(path)
        if loudness is None:
            errors.append("loudness.missing")
        else:
            result["integrated_lufs"] = loudness.get("integrated_lufs")
            result["true_peak_db"] = loudness.get("true_peak_db")
            if loudness.get("measurement_status") != "complete":
                errors.append(str(loudness.get("error_code") or "loudness.unparseable"))
    else:
        loudness = None

    opening = 0.0
    for interval in result["silence_intervals"]:
        if interval.get("start", 1.0) <= 0.1:
            opening = max(opening, float(interval.get("duration", 0.0)))
            break
    result["opening_silence"] = round(opening, 3)
    result["longest_unintended_silence"] = round(
        max((float(item.get("duration", 0.0)) for item in result["silence_intervals"]), default=0.0),
        3,
    )

    gates = {
        "video_stream": video is not None and not any(code.startswith("video_") for code in metadata_errors),
        "audio_stream": audio is not None and not any(code.startswith("audio_") for code in metadata_errors),
        "metadata": not metadata_errors,
        "loudness": bool(loudness and loudness.get("measurement_status") == "complete" and loudness.get("within_target")),
        "opening_silence": silence_probe_ok and result["opening_silence"] <= 0.8,
        "unintended_silence": silence_probe_ok and result["longest_unintended_silence"] <= 1.2,
        "black_frames": visual_probe_ok and not any(item.get("duration", 0.0) >= 0.2 for item in result["black_intervals"]),
        "frozen_frames": visual_probe_ok and not any(item.get("duration", 0.0) >= 1.0 for item in result["freeze_intervals"]),
    }
    result["hard_gates"] = gates
    result["within_target"] = not errors and all(gates.values())
    if errors:
        result["probe_error"] = ",".join(dict.fromkeys(errors))
        result["measurement_status"] = "error" if not video or not audio else "partial"
        result["within_target"] = False
    else:
        result["measurement_status"] = "complete"
        result["probe_error"] = None
    return result


__all__ = ["probe_final_media"]
