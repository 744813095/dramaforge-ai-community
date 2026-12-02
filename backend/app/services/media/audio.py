"""音轨：静音、响度链、BGM 混音。"""

import shutil
from pathlib import Path

from .constants import BGM_SINE_HZ, BGM_VOLUME, LOUDNORM_CHAIN
from .ffmpeg import has_audio_stream, probe_duration, run_ffmpeg


async def make_silence(
    duration: float,
    out_path: Path,
    *,
    sample_rate: int = 24000,
    channels: int = 1,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    layout = "stereo" if channels >= 2 else "mono"
    await run_ffmpeg([
        "-f", "lavfi", "-i", f"anullsrc=channel_layout={layout}:sample_rate={sample_rate}",
        "-t", f"{duration:.3f}", "-c:a", "aac", str(out_path),
    ])
    return out_path


def bgm_filter_complex() -> str:
    return (
        f"[0:a]{LOUDNORM_CHAIN}[main];"
        f"[1:a]volume={BGM_VOLUME}[bgm];"
        "[main][bgm]amix=inputs=2:duration=first:dropout_transition=2,"
        "volume=3.0,alimiter=limit=0.96[a]"
    )


async def mix_bgm_track(input_path: Path, output_path: Path) -> Path:
    """低音量占位 BGM；无音轨时原样复制。"""
    duration = await probe_duration(input_path)
    if duration <= 0:
        shutil.copyfile(input_path, output_path)
        return output_path
    if not await has_audio_stream(input_path):
        shutil.copyfile(input_path, output_path)
        return output_path
    await run_ffmpeg([
        "-i", str(input_path),
        "-f", "lavfi", "-i", f"sine=frequency={BGM_SINE_HZ}:sample_rate=44100",
        "-filter_complex", bgm_filter_complex(),
        "-map", "0:v:0", "-map", "[a]",
        "-t", f"{duration:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
        str(output_path),
    ])
    return output_path