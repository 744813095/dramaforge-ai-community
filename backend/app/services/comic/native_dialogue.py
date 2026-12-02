"""按镜选用已试听的同期对白。选区绑定原视频内容及台词版本。"""
from __future__ import annotations

import asyncio
import hashlib
import math
import tempfile
from pathlib import Path

import numpy as np

from ..media.ffmpeg import probe_duration, run_ffmpeg


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def inspect_native_dialogue(source: Path) -> dict:
    if not source.is_file():
        raise ValueError("缺少已生成的原始动作视频")
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-i", str(source), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
        "-f", "s16le", "-", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    pcm, _ = await process.communicate()
    if process.returncode or len(pcm) < 640:
        raise ValueError("动作视频没有可读取的原声音轨")
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    frames = samples[:len(samples) // 320 * 320].reshape(-1, 320)
    db = 10 * np.log10(np.maximum(np.mean(frames * frames, axis=1), 1e-12))
    # 环境底噪之上的活动只给出试听范围；说话人、文字和环境声由选用者在视频中核对。
    threshold = min(-28.0, max(-43.0, np.percentile(db, 30) + 10.0))
    windows = []
    for index in np.flatnonzero(db >= threshold):
        start = round(float(index) * .02, 3)
        end = round(start + .02, 3)
        if windows and start - windows[-1][1] < .15:
            windows[-1][1] = end
        else:
            windows.append([start, end])
    windows = [span for span in windows if span[1] - span[0] >= .08]
    if not windows:
        raise ValueError("原声音轨中没有可听的对白候选，请沿用配音")
    return {"sha256": await asyncio.to_thread(_sha256, source),
            "duration": min(await probe_duration(source), len(samples) / 16000), "windows": windows}


def validate_native_review(info: dict, review: dict, dialogue: str):
    if review.get("sha256") != info["sha256"] or review.get("dialogue") != dialogue.strip():
        raise ValueError("原视频或分镜台词已更换，请重新试听并选择原声")
    start, end = review["start"], review["end"]
    if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end <= info["duration"] + .01):
        raise ValueError("原声选区必须在本镜音轨范围内")
    if not any(min(end, last) - max(start, first) >= .06 for first, last in info["windows"]):
        raise ValueError("选区内没有可听的对白候选，请核对起止秒数")


async def extract_native_dialogue(source: Path, directory: Path, review: dict, dialogue: str) -> Path:
    info = await inspect_native_dialogue(source)
    validate_native_review(info, review, dialogue)
    start, end = review["start"], review["end"]
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"native_{info['sha256'][:20]}_{round(start * 1000)}_{round(end * 1000)}.m4a"
    if target.is_file() and abs(await probe_duration(target) - (end - start)) < .07:
        return target
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        path = Path(temp) / "dialogue.m4a"
        await run_ffmpeg(["-ss", f"{start:.3f}", "-i", str(source), "-map", "0:a:0", "-vn", "-t",
                          f"{end-start:.3f}", "-ar", "44100", "-ac", "2", "-c:a", "aac", "-b:a", "192k", str(path)])
        path.replace(target)
    return target
