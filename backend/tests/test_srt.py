from pathlib import Path

from app.api.video import ShotTiming, _write_srt


def _t(n, start, end, cap):
    return ShotTiming(shot_number=n, start=start, end=end, caption_text=cap,
                      video_path=Path("x.mp4"), audio_path=Path("x.m4a"))


def test_srt_uses_real_timings(tmp_path):
    srt = tmp_path / "s.srt"
    _write_srt([_t(1, 0.0, 4.5, "你好"), _t(2, 4.5, 9.0, "再见")], srt)
    content = srt.read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:04,500" in content
    assert "00:00:04,500 --> 00:00:09,000" in content
    assert "你好" in content and "再见" in content


def test_srt_skips_empty_caption_but_keeps_index_contiguous(tmp_path):
    srt = tmp_path / "s.srt"
    _write_srt([_t(1, 0.0, 4.0, "甲"), _t(2, 4.0, 7.0, ""), _t(3, 7.0, 10.0, "丙")], srt)
    content = srt.read_text(encoding="utf-8")
    assert "00:00:07,000 --> 00:00:10,000" in content
    blocks = [b for b in content.strip().split("\n\n") if b.strip()]
    assert blocks[1].splitlines()[0] == "2"
    assert "丙" in blocks[1]
