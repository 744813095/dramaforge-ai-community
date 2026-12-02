import hashlib
import subprocess

import pytest

from app.api.video import _fit_video_to_duration, _probe_duration


def _moving_clip(path, duration: float = 2.0):
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i",
            f"testsrc2=size=360x640:rate=30:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _frame_hash(path, at_seconds: float) -> str:
    frame = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-ss", str(at_seconds), "-i", str(path),
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    return hashlib.sha256(frame).hexdigest()


async def test_extends_short_clip_by_retiming_full_motion(tmp_path):
    src = _moving_clip(tmp_path / "moving.mp4", 2.0)
    out = tmp_path / "fit.mp4"
    await _fit_video_to_duration(src, out, 3.5)

    assert abs((await _probe_duration(out)) - 3.5) < 0.2
    assert _frame_hash(out, 2.5) != _frame_hash(out, 3.2)


async def test_rejects_more_than_two_x_stretch(tmp_path, synth_clip):
    src = synth_clip(2.0)
    with pytest.raises(RuntimeError, match="镜头台词过长，需要拆镜或生成更长素材"):
        await _fit_video_to_duration(src, tmp_path / "fit.mp4", 4.1)


async def test_trims_long_clip(tmp_path, synth_clip):
    src = synth_clip(8.0)
    out = tmp_path / "fit.mp4"
    await _fit_video_to_duration(src, out, 5.0)
    assert abs((await _probe_duration(out)) - 5.0) < 0.2


async def test_normalize_aligns_av_to_target(tmp_path, synth_clip, synth_voice):
    from app.api.video import _normalize_clip
    vid = synth_clip(5.0)
    voice = tmp_path / "v.m4a"
    raw = synth_voice(4.0)
    # 先转成 aac，模拟 _generate_tts_audio 的产物
    import subprocess
    subprocess.run(["ffmpeg", "-y", "-i", str(raw), "-c:a", "aac", str(voice)],
                   check=True, capture_output=True)
    out = tmp_path / "clip.mp4"
    await _normalize_clip(vid, out, audio_path=voice, target_dur=5.0, head_pad=0.15)
    assert abs((await _probe_duration(out)) - 5.0) < 0.2
