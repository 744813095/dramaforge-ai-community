"""成片响度探测。

The final-media quality loop needs the machine-readable output from FFmpeg's
``loudnorm`` filter.  The parser deliberately treats a missing or malformed
measurement as a failed measurement instead of silently substituting a
default value.
"""

import asyncio
import json
import math
from pathlib import Path
from typing import Any, Dict, Optional

from .constants import (
    AUDIO_ENCODE_ARGS,
    LUFS_TOLERANCE,
    TARGET_LRA,
    TARGET_LUFS,
    TARGET_TP,
)
from .ffmpeg import has_audio_stream, run_ffmpeg


def _failed_measurement(code: str, note: Optional[str] = None) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "integrated_lufs": None,
        "true_peak_db": None,
        "within_target": False,
        "target_lufs": TARGET_LUFS,
        "target_true_peak_db": TARGET_TP,
        "measurement_status": "error",
        "error_code": code,
    }
    if note:
        result["note"] = note
    return result


def _number(value: Any) -> Optional[float]:
    """Parse a finite loudnorm number, rejecting sentinels such as ``-inf``."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _last_loudnorm_object(stderr: str) -> Optional[Dict[str, Any]]:
    """Find the final JSON object emitted by ``loudnorm``.

    FFmpeg surrounds the JSON block with human-readable log lines.  A raw
    decoder scan is more robust than a greedy regular expression and also
    tolerates future fields added by FFmpeg.
    """
    decoder = json.JSONDecoder()
    found: Optional[Dict[str, Any]] = None
    for index, char in enumerate(stderr):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(stderr[index:])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict) and "input_i" in value and "input_tp" in value:
            found = value
    return found


async def normalize_loudness(
    src: Path,
    dst: Path,
    *,
    target_lufs: Optional[float] = None,
    target_tp: Optional[float] = None,
    stereo: bool = True,
) -> Path:
    """把成片音频母版化到目标响度，并（默认）转成立体声。

    为什么需要这一步：`mix_bgm_for_genre` 只把**人声轨**过 LOUDNORM_CHAIN、BGM 压到
    -26，**整条混音没有终归一**。实测成片落在 -20 LUFS / 单声道 —— 手机上明显偏轻，
    且单声道是"廉价感"的直接来源。项目自己定义了 TARGET_LUFS/TARGET_TP 并用
    `measure_loudness` 校验，但此前没人真正执行归一，等于校验永远不过。

    只重编音频（`-c:v copy`），不动画面。
    """
    if not await has_audio_stream(src):
        return src

    lufs = TARGET_LUFS if target_lufs is None else target_lufs
    tp = TARGET_TP if target_tp is None else target_tp

    args: list[str] = [
        "-i", str(src),
        "-c:v", "copy",
        "-af", f"loudnorm=I={lufs}:TP={tp}:LRA={TARGET_LRA}",
    ]
    if stereo:
        args += ["-ac", "2", "-ar", "44100"]
    args += [*AUDIO_ENCODE_ARGS, str(dst)]
    await run_ffmpeg(args)
    return dst


async def measure_loudness(path: Path) -> Optional[dict]:
    """Return integrated LUFS / true peak from a final media file.

    A missing path remains ``None`` for compatibility with callers that use a
    missing output as "not rendered yet".  Once a path exists, including a
    video-only file, every missing stream, execution, or parse error is
    represented by a failed structured measurement with ``within_target`` set
    to ``False``.
    """
    if not path.exists():
        return None
    try:
        if not await has_audio_stream(path):
            return _failed_measurement("loudness.audio_stream_missing")
    except (OSError, ValueError):
        return _failed_measurement("loudness.stream_probe_failed")

    proc_args = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-i",
        str(path),
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *proc_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
    except (OSError, ValueError):
        return _failed_measurement("loudness.process_unavailable")

    text = stderr.decode(errors="replace")
    if proc.returncode != 0:
        return _failed_measurement("loudness.ffmpeg_failed")

    payload = _last_loudnorm_object(text)
    if payload is None:
        return _failed_measurement("loudness.unparseable")
    integrated = _number(payload.get("input_i"))
    peak = _number(payload.get("input_tp"))
    if integrated is None or peak is None:
        return _failed_measurement("loudness.unparseable")

    within = abs(integrated - TARGET_LUFS) <= LUFS_TOLERANCE and peak <= TARGET_TP
    return {
        "integrated_lufs": round(integrated, 2),
        "true_peak_db": round(peak, 2),
        "within_target": within,
        "target_lufs": TARGET_LUFS,
        "target_true_peak_db": TARGET_TP,
        "measurement_status": "complete",
        "error_code": None,
    }
