"""多说话人台词切分（与 video.py 规则一致）。"""

import re
from typing import Optional

_PARENTHETICAL_RE = re.compile(r"[（(][^）)]*[）)]")
_SPEAKER_PREFIX_RE = re.compile(r"^[\w·一-鿿]{1,12}[：:]\s*")
_QUOTE_CHARS = "「」『』“”‘’《》\"'"


def strip_dialogue_noise(text: str) -> str:
    s = (text or "").strip()
    s = _PARENTHETICAL_RE.sub("", s)
    s = _SPEAKER_PREFIX_RE.sub("", s)
    s = s.translate({ord(c): None for c in _QUOTE_CHARS})
    return re.sub(r"\s+", " ", s).strip()


def segment_dialogue(
    raw: str,
    char_names: list[str],
    primary_name: Optional[str] = None,
) -> list:
    s = (raw or "").strip()
    if not s:
        return []
    names = [n for n in char_names if n]
    if names:
        pattern = re.compile(r"(" + "|".join(re.escape(n) for n in names) + r")\s*[：:]\s*")
        matches = list(pattern.finditer(s))
    else:
        matches = []
    if not matches:
        cleaned = strip_dialogue_noise(s)
        return [(primary_name, cleaned)] if cleaned else []

    segments: list[tuple[str | None, str]] = []
    if matches[0].start() > 0:
        head = strip_dialogue_noise(s[: matches[0].start()])
        if head:
            segments.append((primary_name, head))
    for i, m in enumerate(matches):
        speaker = m.group(1)
        end = matches[i + 1].start() if i + 1 < len(matches) else len(s)
        body = strip_dialogue_noise(s[m.end() : end])
        if body:
            segments.append((speaker, body))
    return segments