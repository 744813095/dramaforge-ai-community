"""漫剧配音：多角色分段 TTS。"""

import asyncio
import hashlib
import re
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from ..media.dialogue import segment_dialogue
from ..media.ffmpeg import probe_duration, run_ffmpeg
from .authorization import StoryboardAuthorizationChanged


def character_voice_maps(
    characters: list[Any],
) -> tuple[dict[str, str], dict[str, str]]:
    voice_id: dict[str, str] = {}
    voice_style: dict[str, str] = {}
    for c in characters:
        name = getattr(c, "name", None) or ""
        if not name:
            continue
        if getattr(c, "voice_id", None):
            voice_id[name] = str(c.voice_id)
        if getattr(c, "voice_style", None):
            voice_style[name] = str(c.voice_style)
    return voice_id, voice_style


async def synthesize_shot_dialogue(
    dialogue: str,
    output_path: Path,
    provider,
    *,
    char_names: list[str],
    primary_name: Optional[str],
    char_voice_id: dict[str, str],
    char_voice_style: dict[str, str],
    tmp_dir: Path,
    before_provider_submit: Optional[Callable[[], Awaitable[bool]]] = None,
) -> float:
    segments = segment_dialogue(dialogue, char_names, primary_name)
    segs = [(sp, t) for sp, t in segments if t.strip()]
    if not segs:
        raise ValueError("空台词")
    seg_files: list[Path] = []
    for i, (speaker, text) in enumerate(segs):
        key = speaker or ""
        voice_id = char_voice_id.get(key) or None
        desc = None if voice_id else (char_voice_style.get(key) or None)
        seg_path = tmp_dir / f"{output_path.stem}_seg{i:02}.m4a"
        # MiMo TTS API 单次最长 800 字符，超长台词分段截断
        if before_provider_submit is not None and not await before_provider_submit():
            raise StoryboardAuthorizationChanged("storyboard_quality_changed")
        await provider.synthesize_speech(
            text[:800], str(seg_path), voice=voice_id, style_prompt=desc
        )
        seg_files.append(seg_path)

    if len(seg_files) == 1:
        await run_ffmpeg(
            ["-i", str(seg_files[0]), "-c:a", "aac", "-b:a", "128k", str(output_path)]
        )
    else:
        args: list = []
        for p in seg_files:
            args.extend(["-i", str(p)])
        n = len(seg_files)
        filt = "".join(f"[{k}:a]" for k in range(n)) + f"concat=n={n}:v=0:a=1[a]"
        await run_ffmpeg(
            args
            + [
                "-filter_complex",
                filt,
                "-map",
                "[a]",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                str(output_path),
            ]
        )

    dur = await probe_duration(output_path)
    if dur <= 0:
        raise RuntimeError("TTS 时长为 0")
    return dur

async def has_audible_voice(path: Path) -> bool:
    """在配乐混入前检测独立人声，保留短促对白和正常停顿。"""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn", "-af", "volumedetect",
        "-f", "null", "-", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    match = re.search(rb"max_volume:\s*([-+0-9.]+) dB", stderr)
    return process.returncode == 0 and match is not None and float(match[1]) > -60


_voice_jobs: dict[Path, asyncio.Task] = {}


async def render_voiced_line(directory: Path, dialogue: str, voice: str, provider) -> Path:
    """试听和正式合成共用同一条角色录音。"""
    path, _ = await render_voiced_line_with_status(directory, dialogue, voice, provider)
    return path


async def render_voiced_line_with_status(directory: Path, dialogue: str, voice: str, provider) -> tuple[Path, bool]:
    """返回实际录音以及本次调用是否复用已有录音或合成任务。"""
    from ..media.subtitles import strip_dialogue_noise

    base = getattr(provider, "primary", provider)
    config = getattr(base, "config", None)
    signature = repr((dialogue, voice, getattr(config, "model", ""), getattr(config, "extra_params", {})))
    target = directory / (hashlib.sha256(signature.encode()).hexdigest()[:24] + ".m4a")
    if target.is_file() and await has_audible_voice(target):
        return target, True

    async def generate():
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            path = Path(tmp) / "line.m4a"
            await provider.synthesize_speech(strip_dialogue_noise(dialogue) or dialogue, str(path), voice=voice)
            if not await has_audible_voice(path):
                raise RuntimeError("配音文件无可听人声，请重试本镜对白")
            path.replace(target)
        return target

    task = _voice_jobs.get(target)
    reused = task is not None
    if task is None:
        task = asyncio.create_task(generate())
        _voice_jobs[target] = task
        task.add_done_callback(lambda _: _voice_jobs.pop(target, None))
    return await asyncio.shield(task), reused


async def retime_voiced_line(source: Path, directory: Path, rate: float) -> Path:
    """用同一录音调语速。atempo 保持音高，原文件仍可供重新剪辑。"""
    if rate == 1:
        return source
    if not 0.8 <= rate <= 1.25:
        raise ValueError("对白语速应在 0.8 到 1.25 倍之间")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:24]
    target = directory / f"{digest}_rate_{rate}.m4a"
    if target.is_file() and await probe_duration(target) > 0:
        return target
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / "line.m4a"
        await run_ffmpeg(["-i", str(source), "-vn", "-af", f"atempo={rate}", "-c:a", "aac", "-b:a", "192k", str(path)])
        path.replace(target)
    return target
