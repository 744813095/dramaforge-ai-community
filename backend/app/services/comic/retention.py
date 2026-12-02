"""留存代理指标：3s 跳出 / 30s 留存（启发式，非真实播放数据）。"""

from __future__ import annotations

from typing import Any, Optional


def _beat(motion: Optional[dict]) -> str:
    if not isinstance(motion, dict):
        return ""
    return (motion.get("beat") or "").strip().lower()


def estimate_retention_proxy(
  storyboards: list,
  *,
  total_duration: float,
  has_opening_hook: bool = False,
) -> dict[str, Any]:
    """根据分镜 beat、镜长、台词密度估算「像不像能留住人」的代理分。"""
    if not storyboards:
        return {
            "hook_3s_score": 0,
            "retention_30s_score": 0,
            "grade": "D",
            "tips": ["无分镜数据"],
            "opening_conflict_in_15s": False,
        }

    shots = sorted(storyboards, key=lambda s: s.shot_number)
    t = 0.0
    hook_3s = 0
    opening_15s_conflict = False
    cuts_in_30s = 0
    dialogue_chars_30s = 0

    for sb in shots:
        dur = float(sb.duration or 2.5)
        start = t
        end = t + dur
        beat = _beat(sb.motion)
        dialogue = (sb.dialogue or "").strip()

        if start < 3.0:
            if beat == "hook" or sb.shot_number == 1:
                hook_3s += 45
            if dialogue and any(k in dialogue for k in ("不", "滚", "离婚", "真相", "谁", "凭什么", "你敢")):
                hook_3s += 35
            if beat in ("reveal", "action", "emotion"):
                hook_3s += 15
        if end <= 15.0 and (beat in ("hook", "reveal", "action") or sb.shot_number == 1):
            opening_15s_conflict = True

        if end <= 30.0:
            cuts_in_30s += 1
            dialogue_chars_30s += len(dialogue)

        t = end

    hook_3s_score = min(100, hook_3s)
    if not opening_15s_conflict and shots:
        hook_3s_score = min(hook_3s_score, 55)

    # 30s 内镜数 8+ 更好；台词适中
    retention_30s = 40
    retention_30s += min(35, cuts_in_30s * 4)
    if 20 <= dialogue_chars_30s <= 120:
        retention_30s += 15
    elif dialogue_chars_30s > 180:
        retention_30s -= 10
    if total_duration >= 45:
        retention_30s += 5
    retention_30s_score = max(0, min(100, retention_30s))

    avg = (hook_3s_score + retention_30s_score) / 2
    grade = "S" if avg >= 85 else "A" if avg >= 75 else "B" if avg >= 65 else "C" if avg >= 50 else "D"
    tips: list[str] = []
    if hook_3s_score < 70:
        tips.append("前 3 秒加强冲突镜头或 hook beat")
    if not opening_15s_conflict:
        tips.append("开场 15 秒内缺少冲突/反转镜")
    if cuts_in_30s < 6:
        tips.append("前 30 秒镜数偏少，建议拆镜加密")

    return {
        "hook_3s_score": int(hook_3s_score),
        "retention_30s_score": int(retention_30s_score),
        "grade": grade,
        "cuts_in_first_30s": cuts_in_30s,
        "opening_conflict_in_15s": opening_15s_conflict,
        "tips": tips,
    }