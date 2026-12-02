"""漫剧镜长与 beat 策略。"""

from __future__ import annotations

import math
from typing import Optional

from ...ai.agents.comic_storyboard import estimate_duration

VALID_BEATS = frozenset({"hook", "dialogue", "emotion", "action", "reveal", "suspense"})

_BEAT_BASE = {
    "hook": 2.0,
    "dialogue": 2.8,
    "emotion": 3.2,
    "action": 2.2,
    "reveal": 2.6,
    "suspense": 2.4,
}

_SHOT_TYPE_ADJ = {
    "特写": 0.2,
    "近景": 0.1,
    "中景": 0.0,
    "全景": 0.15,
    "远景": 0.25,
}


def normalize_beat(beat: Optional[str], *, shot_index: int = 0) -> str:
    b = (beat or "").strip().lower()
    if b in VALID_BEATS:
        return b
    if shot_index == 0:
        return "hook"
    return "dialogue"


def duration_for_shot(
    dialogue: str,
    beat: Optional[str] = None,
    *,
    shot_type: str = "中景",
    shot_index: int = 0,
) -> float:
    """结合台词长度与叙事 beat 估算单镜时长（秒）。"""
    b = normalize_beat(beat, shot_index=shot_index)
    base = _BEAT_BASE.get(b, 2.5)
    from_dialogue = estimate_duration(dialogue)
    st = (shot_type or "中景").strip()
    adj = _SHOT_TYPE_ADJ.get(st, 0.0)
    if not (dialogue or "").strip():
        return round(max(1.5, base + adj), 1)
    return round(max(1.5, max(base, from_dialogue) + adj * 0.5), 1)

def motion_intensity_for_beat(beat: Optional[str]) -> str:
    """供运镜微调：hook/reveal 略强。"""
    b = normalize_beat(beat, shot_index=1)
    if b in ("hook", "reveal", "action"):
        return "medium"
    return "low"


def landscape_shot_range(seconds: int) -> tuple[int, int]:
    """每段实拍式动作素材约五秒，预留剪反应、手部和停顿的余量。"""
    return max(3, math.ceil(seconds / 3.6)), max(4, math.ceil(seconds / 2.6))


def plan_landscape_edits(shots: list[dict], target_seconds: int) -> None:
    """按分镜节奏分配成片时长，跨镜切点固定，其余镜头限于五秒动作素材。"""
    spans = []
    for shot in shots:
        motion = shot["motion"]
        cut = motion.get("dialogue_cut_at")
        if cut is not None:
            spans.append((cut, cut, cut))
            continue
        weight = motion.get("edit_seconds")
        if weight is None:
            if shot["dialogue"].strip():
                weight = shot["duration"]
            elif motion.get("frame_subject") in {"手部", "道具"} or shot.get("beat") == "emotion":
                weight = 1.5
            else:
                weight = 3.0
        spans.append((weight, 0.8, 5.0))

    lower = sum(low for _, low, _ in spans)
    upper = sum(high for _, _, high in spans)
    if not lower <= target_seconds <= upper:
        raise ValueError(f"分镜共 {len(shots)} 镜，可剪 {lower:.1f}–{upper:.1f} 秒，目标 {target_seconds} 秒。请重新拆镜补足剧情时长。")
    # 用同一比例调整导演给的权重；触碰源片上限的镜头由其余镜头分担时长。
    low_scale, high_scale = 0.0, max(high / weight for weight, _, high in spans)
    for _ in range(32):
        scale = (low_scale + high_scale) / 2
        total = sum(max(low, min(high, weight * scale)) for weight, low, high in spans)
        if total < target_seconds:
            low_scale = scale
        else:
            high_scale = scale
    for shot, (weight, low, high) in zip(shots, spans):
        seconds = round(max(low, min(high, weight * high_scale)), 3)
        shot["duration"] = seconds
        shot["motion"]["edit_seconds"] = seconds
