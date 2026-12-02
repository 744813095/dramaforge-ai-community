"""本机离线 TTS 兜底（macOS `say`）。

当未配置云端 TTS provider 时，用系统自带语音合成中文口播，避免成片
全程静音。跨平台安全：仅在检测到 `say` 时启用，否则调用方回退到静音。

接口与 ``BaseAIProvider.synthesize_speech`` 对齐，可直接当作 tts_provider
传入现有合成流水线（probe_duration + apad + mux）。
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Optional

from ..media.ffmpeg import run_ffmpeg

# 优先大陆普通话音色；均为 macOS 自带
_ZH_VOICE_CANDIDATES = ("Tingting", "Meijia", "Sinji")


def find_say_executable() -> Optional[str]:
    return shutil.which("say")


async def _detect_zh_voice(say_path: str) -> Optional[str]:
    """挑选一个可用的中文语音，优先大陆普通话。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            say_path,
            "-v",
            "?",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
    except Exception:
        return None

    text = out.decode("utf-8", errors="ignore")
    for name in _ZH_VOICE_CANDIDATES:
        if name in text:
            return name

    zh_cn: Optional[str] = None
    zh_any: Optional[str] = None
    for line in text.splitlines():
        if "zh_" not in line:
            continue
        name = line.strip().split("  ")[0].split(" (")[0].strip()
        if not name:
            continue
        if "zh_CN" in line and zh_cn is None:
            zh_cn = name
        if zh_any is None:
            zh_any = name
    return zh_cn or zh_any


class LocalTTSProvider:
    """基于 macOS `say` 的最小离线 TTS，接口对齐云端 provider。"""

    source = "local_say"

    def __init__(self, say_path: str, voice: Optional[str] = None):
        self._say = say_path
        self._voice = voice

    @property
    def voice(self) -> Optional[str]:
        return self._voice

    async def synthesize_speech(
        self,
        text: str,
        output_path: str,
        voice: Optional[str] = None,
        style_prompt: Optional[str] = None,
    ) -> str:
        content = (text or "").strip()
        if not content:
            raise ValueError("空文本无法合成")

        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        aiff = out.with_suffix(".say.aiff")

        args = [self._say]
        chosen = voice or self._voice
        if chosen:
            args += ["-v", chosen]
        args += ["-o", str(aiff), content]

        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError("本机 say 合成超时")
        if proc.returncode != 0 or not aiff.exists():
            detail = stderr.decode("utf-8", errors="ignore")[-300:]
            raise RuntimeError(f"本机 say 合成失败: {detail}")

        # 统一为 44100/立体声 m4a，与合成流水线其余片段对齐
        await run_ffmpeg([
            "-i", str(aiff),
            "-ar", "44100", "-ac", "2", "-c:a", "aac",
            str(out),
        ])
        try:
            aiff.unlink()
        except OSError:
            pass
        return str(out)


async def build_local_tts_provider() -> Optional[LocalTTSProvider]:
    """构建本机 TTS 兜底 provider；不可用时返回 None。"""
    say_path = find_say_executable()
    if not say_path:
        return None
    voice = await _detect_zh_voice(say_path)
    return LocalTTSProvider(say_path, voice)
