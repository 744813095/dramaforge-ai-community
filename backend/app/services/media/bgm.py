"""题材化 BGM 垫乐：优先真实音频素材，缺省回退到柔和合成氛围垫（均带 ducking）。"""

import os
import shutil
from pathlib import Path
from typing import Optional

from ...config import BASE_DIR
from .constants import BGM_VOLUME, LOUDNORM_CHAIN
from .ffmpeg import has_audio_stream, probe_duration, run_ffmpeg

_GENRE_PROFILES = {
    "default": {"freqs": (196, 247, 294), "label": "neutral"},
    "都市": {"freqs": (220, 277, 330), "label": "urban"},
    "甜宠": {"freqs": (262, 330, 392), "label": "sweet"},
    "悬疑": {"freqs": (165, 196, 220), "label": "suspense"},
    "古装": {"freqs": (174, 220, 261), "label": "period"},
    "霸道总裁": {"freqs": (196, 247, 311), "label": "ceo"},
    "AI 知识": {"freqs": (196, 262, 330), "label": "tech"},
}

_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}
_PUBLISH_BGM_ERROR_MESSAGE = "发布模式需要可用的真实 BGM 素材"


def resolve_bgm_profile(genre: str) -> dict:
    g = (genre or "").strip()
    for key, profile in _GENRE_PROFILES.items():
        if key != "default" and key in g:
            return profile
    return _GENRE_PROFILES["default"]


def bgm_asset_dir() -> Path:
    """真实 BGM 素材根目录，可用 DF_BGM_DIR 覆盖。"""
    override = os.environ.get("DF_BGM_DIR")
    if override:
        return Path(override)
    return BASE_DIR / "assets" / "bgm"


def _list_audio_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTS
    )


def resolve_bgm_asset(genre: str) -> Optional[Path]:
    """按题材查找真实 BGM 素材：优先题材子目录，其次根目录。找不到返回 None。"""
    root = bgm_asset_dir()
    if not root.is_dir():
        return None

    profile = resolve_bgm_profile(genre)
    label = profile["label"]
    g = (genre or "").strip()

    # 题材子目录（英文 label 或中文题材名）优先
    for sub in (label, g):
        if sub:
            candidates = _list_audio_files(root / sub)
            if candidates:
                return candidates[0]

    top = _list_audio_files(root)
    return top[0] if top else None


async def _mix_real_music(
    input_path: Path, output_path: Path, asset: Path, duration: float
) -> Path:
    fade_out_start = max(0.0, duration - 1.5)
    fc = (
        f"[0:a]{LOUDNORM_CHAIN}[main];"
        f"[1:a]atrim=0:{duration:.2f},asetpts=N/SR/TB,"
        f"afade=t=in:st=0:d=1.2,afade=t=out:st={fade_out_start:.2f}:d=1.5,"
        "loudnorm=I=-26:TP=-2:LRA=8[bg];"
        "[main][bg]amix=inputs=2:duration=first:dropout_transition=2,"
        "volume=2.0,alimiter=limit=0.96[a]"
    )
    await run_ffmpeg([
        "-i", str(input_path),
        "-stream_loop", "-1", "-i", str(asset),
        "-filter_complex", fc,
        "-map", "0:v:0", "-map", "[a]",
        "-t", f"{duration:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
        str(output_path),
    ])
    return output_path


async def _mix_synth_pad(
    input_path: Path, output_path: Path, genre: str, duration: float
) -> Path:
    """真实素材缺省时的柔和合成氛围垫：慢速 tremolo + 低通，去除刺耳蜂鸣感。"""
    profile = resolve_bgm_profile(genre)
    f1, f2, f3 = profile["freqs"]
    d = duration + 0.5
    fc = (
        f"[0:a]{LOUDNORM_CHAIN}[main];"
        f"sine=frequency={f1}:duration={d}[a1];"
        f"sine=frequency={f2}:duration={d}[a2];"
        f"sine=frequency={f3}:duration={d}[a3];"
        "[a1][a2][a3]amix=inputs=3:duration=first,"
        "tremolo=f=0.18:d=0.6,lowpass=f=900,"
        f"volume={BGM_VOLUME}[bg];"
        "[main][bg]amix=inputs=2:duration=first:dropout_transition=2,"
        "volume=2.2,alimiter=limit=0.96[a]"
    )
    await run_ffmpeg([
        "-i", str(input_path),
        "-filter_complex", fc,
        "-map", "0:v:0", "-map", "[a]",
        "-t", f"{duration:.2f}",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
        str(output_path),
    ])
    return output_path


async def mix_bgm_for_genre(
    input_path: Path,
    output_path: Path,
    *,
    genre: str = "",
    require_real_asset: bool = False,
) -> Path:
    """Mix a genre track, or a clearly marked synthetic preview pad.

    Publish mode is deliberately strict: if no verified real asset is
    available (or FFmpeg cannot mix it), callers receive a stable
    ``bgm.missing`` error instead of silently shipping a generated tone.
    """
    # Lazy import keeps the historical media module graph acyclic.  The
    # composer imports this function, while this module only needs the error
    # type when strict publish mode is requested.
    def _publish_error(message: str):
        from .publish_composer import PublishComposeError

        return PublishComposeError("bgm.missing", message)

    if require_real_asset:
        # Publish mode is one strict boundary: no probe, input, asset, or
        # mixing implementation detail may escape as an unstable error.
        try:
            strict_input = Path(input_path)
            strict_output = Path(output_path)
            duration = await probe_duration(strict_input)
            if duration <= 0:
                raise RuntimeError("invalid BGM input duration")
            if not await has_audio_stream(strict_input):
                raise RuntimeError("BGM input has no audio stream")
            asset = resolve_bgm_asset(genre)
            if asset is None:
                raise RuntimeError("no real BGM asset")
            return await _mix_real_music(strict_input, strict_output, asset, duration)
        except Exception:
            raise _publish_error(_PUBLISH_BGM_ERROR_MESSAGE) from None

    output_path = Path(output_path)
    duration = await probe_duration(input_path)
    if duration <= 0:
        shutil.copyfile(input_path, output_path)
        return output_path
    if not await has_audio_stream(input_path):
        shutil.copyfile(input_path, output_path)
        return output_path

    asset = resolve_bgm_asset(genre)
    if asset is not None:
        try:
            return await _mix_real_music(input_path, output_path, asset, duration)
        except Exception:
            # Preview fallback is intentionally visible but never exposes
            # provider stderr, exception text, or filesystem paths.
            import warnings

            warnings.warn(
                "真实 BGM 混音失败，预览模式回退到合成垫",
                RuntimeWarning,
                stacklevel=2,
            )
    else:
        import warnings

        warnings.warn(
            "未找到真实 BGM 素材，预览模式使用合成垫",
            RuntimeWarning,
            stacklevel=2,
        )
    return await _mix_synth_pad(input_path, output_path, genre, duration)
