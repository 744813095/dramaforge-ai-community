"""Speech style helpers for AI knowledge videos."""

from __future__ import annotations

import re
from typing import Any


AI_KNOWLEDGE_HOST_PRESET: dict[str, Any] = {
    "name": "AI 知识主播",
    "voice": "presenter_male",
    "tempo": 0.96,
    "style_prompt": (
        "AI 知识主播。自然口播，像真人在解释一个实用技巧。"
        "语速稍慢一点，吐字清楚，有自然停顿。"
        "语气专业但不端着，重点处有一点兴奋感，避免机械念稿。"
    ),
}


def humanize_host_narration(
    text: str,
    *,
    max_chars: int = 30,
    lead_in: bool = False,
) -> str:
    """Make narration easier for TTS: short lines and pause punctuation.

    lead_in 已废弃：不再自动插入「你看」等口头禅，开场由文稿本身决定。
    """
    del lead_in  # kept for call-site compatibility; never inject host markers
    value = re.sub(r"\s+", "", text or "").strip()
    if not value:
        return ""

    value = _normalize_spoken_punctuation(value)
    # Strip leftover forced host markers from older drafts / fallbacks.
    value = re.sub(r"^(?:你看|注意|重点来了|简单说)[，,：:\s]*", "", value)
    chunks: list[str] = []
    for sentence in _split_spoken_units(value):
        cleaned = re.sub(r"^(?:你看|注意|重点来了|简单说)[，,：:\s]*", "", sentence).strip()
        if cleaned:
            chunks.extend(_chunk_sentence(cleaned, max_chars=max_chars))

    return "\n".join(_with_pause_punctuation(chunk) for chunk in chunks if chunk)


def tts_kwargs_for_host() -> dict[str, str]:
    return {
        "voice": str(AI_KNOWLEDGE_HOST_PRESET["voice"]),
        "style_prompt": str(AI_KNOWLEDGE_HOST_PRESET["style_prompt"]),
    }


def tts_tempo_for_host() -> float:
    return float(AI_KNOWLEDGE_HOST_PRESET["tempo"])


def _normalize_spoken_punctuation(text: str) -> str:
    value = re.sub(r"(?:^|[。！？!?；;\n])\s*(开场|第一点|第二点|第三点|实操建议|结尾)\s*[：:]", "。", text)
    replacements = [
        ("，你只要", "。你只要"),
        ("，现在", "。现在"),
        ("，其实", "。其实"),
        ("，重点", "。重点"),
        ("，第一步", "。第一步"),
        ("，第二步", "。第二步"),
        ("，第三步", "。第三步"),
        ("，把", "。把"),
        ("，再", "。再"),
        ("，最后", "。最后"),
        ("，但", "。但"),
        ("，所以", "。所以"),
    ]
    for source, target in replacements:
        value = value.replace(source, target)
    return value.strip("。")


def _split_spoken_units(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])", text)
    units = [part.strip() for part in parts if part.strip()]
    return units or [text]


def _chunk_sentence(sentence: str, *, max_chars: int) -> list[str]:
    sentence = sentence.strip()
    if len(sentence) <= max_chars:
        return [sentence]

    chunks: list[str] = []
    current = ""
    for token in re.split(r"([，、：:])", sentence):
        if not token:
            continue
        candidate = current + token
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current.rstrip("，、：:"))
            current = token.lstrip("，、：:")
        while len(current) > max_chars:
            chunks.append(current[:max_chars])
            current = current[max_chars:]
    if current:
        chunks.append(current.rstrip("，、：:"))
    return chunks


def _starts_with_host_marker(text: str) -> bool:
    return text.startswith(("你看", "注意", "重点", "先说结论", "简单说"))


def _with_pause_punctuation(text: str) -> str:
    value = text.strip()
    if not value:
        return value
    if value.endswith(("。", "！", "？", "!", "?")):
        return value
    return f"{value}。"
