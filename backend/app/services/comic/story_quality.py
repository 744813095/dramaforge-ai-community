"""Deterministic story-structure checks for comic storyboards."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..production.contracts import (
    Domain,
    FindingSeverity,
    QualityFinding,
)


KeyShotReason = Literal[
    "opening",
    "conflict",
    "emotion",
    "action",
    "reveal",
    "cliffhanger",
]


class KeyShotDecision(BaseModel):
    """Explain why a storyboard should use premium key-shot treatment."""

    is_key: bool
    reasons: list[KeyShotReason] = Field(default_factory=list)
    position: int = Field(ge=1)
    total: int = Field(ge=1)


class StoryStructureReport(BaseModel):
    """Public, serializable result of the deterministic story gate."""

    score: int = Field(ge=0, le=100)
    rhythm: int = Field(ge=0, le=100)
    findings: list[QualityFinding] = Field(default_factory=list)
    has_blocking_issues: bool = False


_CHINESE_CHARACTER = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_SPACE = re.compile(r"\s+")
STORY_GATE_MARKER_KEY = "_comic_story_gate"
STORY_GATE_OWNER = "comic.story_structure.v1"

_THREAT = (
    "威胁",
    "警告",
    "让你后悔",
    "你会后悔",
    "不放过",
    "杀了",
    "毁掉",
    "否则",
    "再走一步",
    "threat",
    "threats",
    "threaten",
    "threatens",
    "threatened",
    "threatening",
    "or else",
    "you'll regret",
    "you will regret",
)
_DISCOVERY = (
    "发现",
    "察觉",
    "找到",
    "真相",
    "秘密曝光",
    "揭开",
    "discover",
    "discovers",
    "discovered",
    "discovering",
    "finds out",
    "found out",
    "uncovers",
    "uncovered",
)
_SURPRISE = (
    "突然",
    "竟然",
    "没想到",
    "出乎意料",
    "震惊",
    "surprise",
    "surprises",
    "surprised",
    "suddenly",
    "unexpected",
)
_DEADLINE = (
    "倒计时",
    "最后期限",
    "来不及",
    "午夜前",
    "天亮前",
    "deadline",
    "countdown",
    "before midnight",
    "before dawn",
)
_CONFRONTATION = (
    "对峙",
    "冲突",
    "争吵",
    "争执",
    "质问",
    "怒斥",
    "对抗",
    "撕破脸",
    "confront",
    "confronts",
    "confronted",
    "confronting",
    "argue",
    "argues",
    "argued",
    "arguing",
    "argument",
    "arguments",
    "clash",
    "clashes",
    "clashed",
    "conflict",
    "conflicts",
)
_HUMILIATION = (
    "羞辱",
    "嘲讽",
    "嘲笑",
    "当众打脸",
    "扇耳光",
    "humiliate",
    "humiliates",
    "humiliated",
    "humiliating",
    "mock",
    "mocks",
    "mocked",
    "mocking",
    "slap",
    "slaps",
    "slapped",
)
_REVEAL = (
    "揭穿",
    "揭露",
    "曝光",
    "原来是",
    "原来你",
    "原来他",
    "原来她",
    "原来它",
    "原来他们",
    "原来她们",
    "身份暴露",
    "真相大白",
    "reveal",
    "reveals",
    "revealed",
    "revealing",
    "expose",
    "exposes",
    "exposed",
    "truth is",
)
_REVERSAL = (
    "反转",
    "逆转",
    "却发现",
    "没想到",
    "局势突变",
    "reversal",
    "turns the tables",
    "plot twist",
)
_EMOTION = (
    "怒吼",
    "咆哮",
    "崩溃",
    "痛哭",
    "尖叫",
    "暴怒",
    "失声",
    "erupts",
    "screams",
    "shouts",
    "shout",
    "shouted",
    "shouting",
    "breaks down",
    "bursts into tears",
)
_ACTION = (
    "挥拳",
    "砸门",
    "打斗",
    "扭打",
    "追逐",
    "追赶",
    "逃跑",
    "冲向",
    "扑向",
    "推开",
    "拔刀",
    "开枪",
    "爆炸",
    "strikes",
    "punches",
    "fights",
    "fight",
    "fought",
    "fighting",
    "chases",
    "runs away",
    "rushes at",
    "explodes",
)
_STATE_CHANGE = (
    "熄灭",
    "亮起",
    "打开",
    "关闭",
    "倒下",
    "消失",
    "出现",
    "碎裂",
    "崩塌",
    "变成",
    "变红",
    "陷入黑暗",
    "身份改变",
    "状态改变",
    "goes dark",
    "lights up",
    "opens",
    "open",
    "opened",
    "opening",
    "closes",
    "collapses",
    "disappears",
    "appears",
    "turns red",
    "changes into",
)
_CLIFFHANGER = (
    "未完待续",
    "下集",
    "究竟",
    "到底是谁",
    "门后是谁",
    "真凶是谁",
    "to be continued",
    "who is",
    "what happens next",
)
_ACTION_ENVIRONMENT_BEATS = frozenset(
    {"action", "environment", "动作", "环境"}
)
_SHOT_TYPE_ALIASES = {
    "中景": "medium",
    "中景镜头": "medium",
    "medium": "medium",
    "mediumshot": "medium",
    "近景": "close",
    "近景镜头": "close",
    "close": "close",
    "closeshot": "close",
    "closeup": "closeup",
    "特写": "closeup",
    "extremecloseup": "closeup",
    "全景": "full",
    "fullshot": "full",
    "远景": "wide",
    "wide": "wide",
    "wideshot": "wide",
}


def _value(source: Any, name: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(name)
    if source is None:
        return None
    try:
        return getattr(source, name, None)
    except Exception:
        return None


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _SPACE.sub(" ", value).strip()


def _duration(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(seconds) or seconds < 0:
        return 0.0
    return seconds


def _combined_text(storyboard: Any) -> str:
    parts: list[str] = []
    for key in ("action", "description", "dialogue"):
        value = _text(_value(storyboard, key))
        if key == "description":
            value = re.sub(
                r"[。.!！](?:单人|主次双人|双人|面对面|三人|四人|多人).*$",
                "",
                value,
            ).strip()
        if value and value not in parts:
            parts.append(value)
    return " ".join(parts).lower()


def _contains(text: str, terms: Sequence[str]) -> bool:
    """Match Chinese phrases literally and English terms on token boundaries."""

    for term in terms:
        if re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", term):
            if term in text:
                return True
            continue
        phrase = re.escape(term.lower()).replace(r"\ ", r"\s+")
        if re.search(rf"(?<![a-z0-9]){phrase}(?![a-z0-9])", text):
            return True
    return False


def _beat_values(storyboard: Any) -> list[str]:
    values = [_text(_value(storyboard, "beat")).lower()]
    motion = _value(storyboard, "motion")
    if isinstance(motion, Mapping):
        values.append(_text(motion.get("beat")).lower())
    return [value for value in values if value]


def _has_question(text: str) -> bool:
    return "?" in text or "？" in text


def _has_state_change(text: str) -> bool:
    return _contains(text, _STATE_CHANGE)


def _has_action(storyboard: Any, text: str | None = None) -> bool:
    combined = _combined_text(storyboard) if text is None else text
    return "action" in _beat_values(storyboard) or _contains(combined, _ACTION)


def _has_reveal(text: str) -> bool:
    return _contains(text, _REVEAL) or _contains(text, _REVERSAL)


def _has_conflict(storyboard: Any, text: str | None = None) -> bool:
    combined = _combined_text(storyboard) if text is None else text
    return (
        _contains(combined, _CONFRONTATION)
        or _contains(combined, _HUMILIATION)
        or _contains(combined, _THREAT)
        or _has_action(storyboard, combined)
        or _has_reveal(combined)
        or _contains(combined, _EMOTION)
    )


def _has_hook(storyboard: Any) -> bool:
    combined = _combined_text(storyboard)
    return (
        _has_question(combined)
        or _contains(combined, _THREAT)
        or _contains(combined, _DISCOVERY)
        or _contains(combined, _SURPRISE)
        or _contains(combined, _DEADLINE)
        or _has_conflict(storyboard, combined)
        or _has_state_change(combined)
    )


def _has_action_or_state_change(storyboard: Any) -> bool:
    combined = _combined_text(storyboard)
    return _has_action(storyboard, combined) or _has_state_change(combined)


def _normalized_shot_type(storyboard: Any) -> str:
    value = _text(_value(storyboard, "shot_type")).lower()
    normalized = re.sub(r"[\s_\-]+", "", value)
    if not normalized:
        return ""
    return _SHOT_TYPE_ALIASES.get(normalized, normalized)


def _shot_number(storyboard: Any, fallback: int) -> int:
    raw = _value(storyboard, "shot_number")
    if isinstance(raw, bool):
        return fallback
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return value if value >= 1 else fallback


def _shot_id(storyboard: Any, fallback: int) -> str:
    raw = _value(storyboard, "id")
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        value = str(raw).strip()
        if value:
            return value
    return str(_shot_number(storyboard, fallback))


def _leading_window(storyboards: list[Any], seconds: float) -> list[Any]:
    selected: list[Any] = []
    cursor = 0.0
    for storyboard in storyboards:
        duration = _duration(_value(storyboard, "duration"))
        if duration > 0 and cursor < seconds:
            selected.append(storyboard)
        cursor += duration
        if cursor >= seconds:
            break
    return selected


def _finding(
    code: str,
    severity: FindingSeverity,
    message: str,
    *,
    evidence: dict[str, Any],
    threshold: float | None = None,
    shot_id: str | None = None,
    suggested_action: str,
) -> QualityFinding:
    return QualityFinding(
        code=code,
        severity=severity,
        domain=Domain.COMIC,
        shot_id=shot_id,
        detector="comic.story_structure.v1",
        threshold=threshold,
        message=message,
        evidence=evidence,
        suggested_action=suggested_action,
        blocks_publish=severity == FindingSeverity.BLOCKING,
    )


def evaluate_story_structure(storyboards: Any) -> StoryStructureReport:
    """Evaluate hooks, conflict timing, dialogue rhythm, and visual repetition."""

    if isinstance(storyboards, Sequence) and not isinstance(
        storyboards, (str, bytes, bytearray)
    ):
        shots = list(storyboards)
    else:
        shots = []

    findings: list[QualityFinding] = []
    opening = _leading_window(shots, 3.0)
    if not opening or not any(_has_hook(item) for item in opening):
        findings.append(
            _finding(
                "comic.hook.missing",
                FindingSeverity.BLOCKING,
                "开场 3 秒缺少问题、威胁、发现、意外、期限、冲突或可见状态变化",
                evidence={
                    "window_seconds": 3.0,
                    "shot_numbers": [
                        _shot_number(item, index)
                        for index, item in enumerate(opening, start=1)
                    ],
                },
                suggested_action="重写开场镜头，加入可见且可理解的叙事事件",
            )
        )

    conflict = _leading_window(shots, 15.0)
    if not conflict or not any(_has_conflict(item) for item in conflict):
        findings.append(
            _finding(
                "comic.conflict.late",
                FindingSeverity.BLOCKING,
                "前 15 秒未出现明确对抗、羞辱、威胁、动作、揭露、反转或情绪爆发",
                evidence={
                    "window_seconds": 15.0,
                    "shot_numbers": [
                        _shot_number(item, index)
                        for index, item in enumerate(conflict, start=1)
                    ],
                },
                suggested_action="把核心冲突或反转前移到前 15 秒",
            )
        )

    total_duration = round(
        sum(_duration(_value(item, "duration")) for item in shots), 4
    )
    spoken_chinese = sum(
        len(_CHINESE_CHARACTER.findall(_text(_value(item, "dialogue"))))
        for item in shots
    )
    dialogue_density = (
        round(spoken_chinese / total_duration, 4) if total_duration > 0 else 0.0
    )
    tagged_action_environment = sum(
        1
        for item in shots
        if any(beat in _ACTION_ENVIRONMENT_BEATS for beat in _beat_values(item))
    )
    exempt = bool(shots) and tagged_action_environment > len(shots) / 2
    if dialogue_density < 2.5 and not exempt:
        findings.append(
            _finding(
                "comic.dialogue.sparse",
                FindingSeverity.WARNING,
                "中文口播密度低于 2.5 字/秒，叙事信息可能不足",
                evidence={
                    "spoken_chinese_characters": spoken_chinese,
                    "total_duration": total_duration,
                    "characters_per_second": dialogue_density,
                    "action_environment_shots": tagged_action_environment,
                    "shot_count": len(shots),
                },
                threshold=2.5,
                suggested_action="补充有效台词，或把动作/环境镜头显式标注为 action/environment",
            )
        )

    for start in range(max(0, len(shots) - 2)):
        window = shots[start : start + 3]
        shot_types = [_normalized_shot_type(item) for item in window]
        if (
            shot_types[0]
            and len(set(shot_types)) == 1
            and not any(_has_action_or_state_change(item) for item in window)
        ):
            numbers = [
                _shot_number(item, start + offset + 1)
                for offset, item in enumerate(window)
            ]
            findings.append(
                _finding(
                    "comic.visual.repetitive",
                    FindingSeverity.WARNING,
                    "连续三个镜头景别重复且缺少动作或状态变化",
                    evidence={
                        "window_start": start + 1,
                        "shot_numbers": numbers,
                        "normalized_shot_type": shot_types[0],
                    },
                    shot_id=_shot_id(window[0], start + 1),
                    suggested_action="调整至少一个景别，或加入明确动作/状态变化",
                )
            )

    blocking_count = sum(1 for finding in findings if finding.blocks_publish)
    warning_codes = [
        finding.code for finding in findings if not finding.blocks_publish
    ]
    score = 100 - blocking_count * 30
    if "comic.dialogue.sparse" in warning_codes:
        score -= 15
    score -= min(25, warning_codes.count("comic.visual.repetitive") * 5)
    score = max(0, min(100, score))
    return StoryStructureReport(
        score=score,
        rhythm=score,
        findings=findings,
        has_blocking_issues=blocking_count > 0,
    )


def apply_story_review_hold(
    episode: Any,
    report: StoryStructureReport,
    *,
    profile: str,
) -> None:
    """Persist or release only the review hold owned by this story detector."""

    if profile != "publish":
        return

    quality = (
        dict(episode.quality_score)
        if isinstance(getattr(episode, "quality_score", None), Mapping)
        else {}
    )
    raw_marker = quality.get(STORY_GATE_MARKER_KEY)
    marker = dict(raw_marker) if isinstance(raw_marker, Mapping) else {}
    is_story_marker = marker.get("owner") == STORY_GATE_OWNER

    if report.has_blocking_issues:
        if is_story_marker:
            owns_status = marker.get("owns_status") is True
            previous_status = marker.get("previous_status")
        else:
            current_status = getattr(episode, "status", None)
            owns_status = current_status != "review_required"
            previous_status = current_status if owns_status else None
        quality[STORY_GATE_MARKER_KEY] = {
            "owner": STORY_GATE_OWNER,
            "owns_status": owns_status,
            "previous_status": previous_status,
            "blocking_codes": [
                finding.code
                for finding in report.findings
                if finding.blocks_publish
            ],
        }
        episode.quality_score = quality
        episode.status = "review_required"
        return

    if not is_story_marker:
        return

    if marker.get("owns_status") is True and episode.status == "review_required":
        previous_status = marker.get("previous_status")
        episode.status = (
            previous_status
            if isinstance(previous_status, str)
            and previous_status
            and previous_status != "review_required"
            else "written"
        )
    quality.pop(STORY_GATE_MARKER_KEY, None)
    episode.quality_score = quality


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number


def classify_key_shot(
    storyboard: Any,
    position: Any,
    total: Any,
) -> KeyShotDecision:
    """Classify a storyboard using stable, ordered routing reason tokens."""

    normalized_total = max(1, _safe_int(total, 1))
    normalized_position = min(
        normalized_total,
        max(1, _safe_int(position, 1)),
    )
    combined = _combined_text(storyboard)
    beats = set(_beat_values(storyboard))
    reasons: list[KeyShotReason] = []

    if normalized_position == 1:
        reasons.append("opening")
    if _has_conflict(storyboard, combined):
        reasons.append("conflict")
    if "emotion" in beats or _contains(combined, _EMOTION):
        reasons.append("emotion")
    if _has_action(storyboard, combined):
        reasons.append("action")
    if "reveal" in beats or _has_reveal(combined):
        reasons.append("reveal")
    if normalized_position == normalized_total and (
        "suspense" in beats
        or _has_question(combined)
        or _contains(combined, _CLIFFHANGER)
    ):
        reasons.append("cliffhanger")

    return KeyShotDecision(
        is_key=bool(reasons),
        reasons=reasons,
        position=normalized_position,
        total=normalized_total,
    )


__all__ = [
    "KeyShotDecision",
    "StoryStructureReport",
    "STORY_GATE_MARKER_KEY",
    "STORY_GATE_OWNER",
    "apply_story_review_hold",
    "classify_key_shot",
    "evaluate_story_structure",
]
