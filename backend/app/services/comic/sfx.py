"""分镜音效：lavfi 短脉冲叠在音轨上。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..media.ffmpeg import has_audio_stream, probe_duration, run_ffmpeg

_SFX_KEYWORDS = {
    "门": "sine=frequency=120:duration=0.15",
    "脚步": "anoisesrc=d=0.12:color=pink",
    "手机": "sine=frequency=880:duration=0.08",
    "消息": "sine=frequency=660:duration=0.06",
    "敲": "sine=frequency=200:duration=0.1",
    "雷": "anoisesrc=d=0.25:color=brown",
    "雨": "anoisesrc=d=0.3:color=pink",
    # ── 中式民俗（婚俗/古装题材）──
    # 锣：低频正弦 + 金属噪声，尾音拖长
    "锣": "sine=frequency=170:duration=0.9",
    "鼓": "sine=frequency=90:duration=0.35",
    "唢呐": "sine=frequency=520:duration=0.5",
    "爆竹": "anoisesrc=d=0.12:color=white",
    "鞭炮": "anoisesrc=d=0.12:color=white",
    "喜乐": "sine=frequency=392:duration=0.6",
    "轿": "anoisesrc=d=0.2:color=pink",
    "风": "anoisesrc=d=0.5:color=brown",
    "人群": "anoisesrc=d=0.6:color=pink",
}


def pick_sfx_lavfi(sound_effect: str) -> Optional[str]:
    text = (sound_effect or "").strip()
    if not text:
        return None
    for kw, src in _SFX_KEYWORDS.items():
        if kw in text:
            return src
    return "sine=frequency=440:duration=0.05"


async def mix_sfx_on_voice(voice_path: Path, sound_effect: str, out_path: Path) -> Path:
    lavfi = pick_sfx_lavfi(sound_effect)
    if not lavfi:
        if voice_path != out_path:
            import shutil
            shutil.copyfile(voice_path, out_path)
        return out_path

    dur = await probe_duration(voice_path)
    if dur <= 0:
        import shutil
        shutil.copyfile(voice_path, out_path)
        return out_path

    if await has_audio_stream(voice_path):
        await run_ffmpeg([
            "-i", str(voice_path),
            "-f", "lavfi", "-i", lavfi,
            "-filter_complex", "[0:a][1:a]amix=inputs=2:duration=first:dropout_transition=0,volume=1.1[a]",
            "-map", "[a]", "-t", f"{dur:.3f}", "-c:a", "aac", "-b:a", "128k", str(out_path),
        ])
    else:
        await run_ffmpeg([
            "-f", "lavfi", "-i", lavfi,
            "-t", f"{min(dur, 0.3):.3f}", "-c:a", "aac", str(out_path),
        ])
    return out_path