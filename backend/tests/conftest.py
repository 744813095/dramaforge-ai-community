"""测试夹具：用 ffmpeg 合成已知时长的视频/音频，避免依赖真实 AI provider。"""
import subprocess
from pathlib import Path

import pytest


def _ffmpeg(args: list[str]) -> None:
    subprocess.run(["ffmpeg", "-y", *args], check=True, capture_output=True)


@pytest.fixture
def synth_clip(tmp_path):
    """生成一个纯色视频，时长 dur 秒，720x1280。"""
    def make(dur: float, name: str = "in.mp4") -> Path:
        p = tmp_path / name
        _ffmpeg(["-f", "lavfi", "-i", f"color=c=blue:s=720x1280:d={dur}",
                 "-r", "30", "-pix_fmt", "yuv420p", str(p)])
        return p
    return make


@pytest.fixture
def synth_voice(tmp_path):
    """生成一个正弦波音频，时长 dur 秒，模拟 TTS 输出（24kHz 单声道）。"""
    def make(dur: float, name: str = "voice.wav") -> Path:
        p = tmp_path / name
        _ffmpeg(["-f", "lavfi", "-i", f"sine=frequency=300:duration={dur}",
                 "-ar", "24000", "-ac", "1", str(p)])
        return p
    return make


class FakeTTSProvider:
    """模拟 provider.synthesize_speech：写一段已知时长的正弦波，或抛错。"""
    def __init__(self, dur: float = 4.0, fail: bool = False):
        self.dur = dur
        self.fail = fail
        self.calls = 0

    async def synthesize_speech(self, text: str, out_path: str, voice=None, style_prompt=None) -> None:
        self.calls += 1
        if self.fail:
            raise RuntimeError("fake provider boom")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i",
             f"sine=frequency=300:duration={self.dur}",
             "-ar", "24000", "-ac", "1", out_path],
            check=True, capture_output=True,
        )


@pytest.fixture
def fake_provider():
    return FakeTTSProvider
