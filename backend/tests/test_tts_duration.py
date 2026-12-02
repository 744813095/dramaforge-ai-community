import pytest

from app.api.video import _generate_tts_audio, _probe_duration


async def test_returns_real_duration_no_truncation(tmp_path, fake_provider):
    out = tmp_path / "shot.m4a"
    provider = fake_provider(dur=6.0)          # 6 秒台词
    dur = await _generate_tts_audio("一段很长的台词" * 5, out, provider=provider)
    assert out.exists()
    assert abs(dur - 6.0) < 0.4                # 返回真实时长，未被截到 3s
    assert abs((await _probe_duration(out)) - 6.0) < 0.4


async def test_retries_once_then_raises(tmp_path, fake_provider):
    out = tmp_path / "shot.m4a"
    provider = fake_provider(fail=True)
    with pytest.raises(RuntimeError):
        await _generate_tts_audio("台词", out, provider=provider)
    assert provider.calls == 2                 # 1 次 + 重试 1 次
    assert not out.exists()                    # 不得留下「静音冒充」产物


async def test_empty_text_raises(tmp_path, fake_provider):
    out = tmp_path / "shot.m4a"
    with pytest.raises(ValueError):
        await _generate_tts_audio("   ", out, provider=fake_provider(dur=3.0))
