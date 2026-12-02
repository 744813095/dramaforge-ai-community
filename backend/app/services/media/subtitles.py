"""字幕清洗、SRT 与烧录滤镜（短剧 + 漫剧统一）。"""

import re
from pathlib import Path

_PARENTHETICAL_RE = re.compile(r"[（(][^）)]*[）)]")
_SPEAKER_PREFIX_RE = re.compile(r"^[\w·一-鿿]{1,12}[：:]\s*")
_QUOTE_CHARS = "「」『』“”‘’《》\"'"


def strip_dialogue_noise(text: str) -> str:
    """供 TTS 与字幕：去舞台提示、说话人前缀、引号。"""
    s = (text or "").strip()
    s = _PARENTHETICAL_RE.sub("", s)
    s = _SPEAKER_PREFIX_RE.sub("", s)
    s = s.translate({ord(c): None for c in _QUOTE_CHARS})
    return re.sub(r"\s+", " ", s).strip()


def clean_spoken(text: str) -> str:
    return strip_dialogue_noise(text)


def clean_caption(text: str) -> str:
    return strip_dialogue_noise(text)


def caption_for_subtitle(text: str, max_chars: int = 42) -> str:
    s = strip_dialogue_noise(text)
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1].rstrip() + "…"


def srt_timestamp(seconds: float) -> str:
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def write_episode_srt(shots: list, path) -> None:
    """shots: [{dialogue, duration}, ...] 按顺序累加时间轴。"""
    path = Path(path)
    lines: list[str] = []
    index = 1
    cursor = 0.0
    for shot in shots:
        dur = float(shot.get("duration") or 2.5)
        text = caption_for_subtitle(shot.get("dialogue") or "")
        if text:
            start = cursor + shot.get("caption_start", 0.0)
            end = cursor + shot.get("caption_end", dur)
            lines.extend([
                str(index),
                f"{srt_timestamp(start)} --> {srt_timestamp(end)}",
                text,
                "",
            ])
            index += 1
        cursor += dur
    path.write_text("\n".join(lines), encoding="utf-8")


def escape_subtitles_path(srt_path: Path) -> str:
    """Escape a local subtitle filename for FFmpeg's filter argument.

    The filter parser treats ``:``, ``'`` and backslashes as delimiters.  Do
    not use shell quoting here: ``subtitles_vf_filter`` is passed directly to
    ``create_subprocess_exec`` and must remain a filter expression.
    """
    return str(srt_path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def subtitles_vf_filter(
    srt_path: Path,
    *,
    margin_v: int = 72,
    fontsize: int = 22,
    outline: int = 2,
) -> str:
    """生成带竖屏安全区的 subtitles 滤镜片段。"""
    esc = escape_subtitles_path(srt_path)
    if int(margin_v) < 0:
        raise ValueError("subtitle margin must be non-negative")
    style = f"Alignment=2,MarginV={int(margin_v)},Fontsize={fontsize},Outline={outline},Shadow=1"
    return f"subtitles='{esc}':force_style='{style}'"
