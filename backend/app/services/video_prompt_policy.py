"""Pure policy for budgeted, non-duplicating video prompts."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable


DEFAULT_VIDEO_PROMPT_LIMIT = 1800
SILENT_SOURCE_DIRECTIVE = (
    "CRITICAL AUDIO: silent source video only; no generated dialogue, vocals, or "
    "speech; no singing, voice-over, or lip-synced words."
)


class DuplicateVideoPrompt(ValueError):
    """Raised before a Provider call when a retry prompt was already submitted."""


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


def prompt_fingerprint(prompt: str) -> str:
    normalized = _text(prompt)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def ensure_distinct_prompt(prompt: str, prior_fingerprints: Collection[str]) -> str:
    fingerprint = prompt_fingerprint(prompt)
    if fingerprint in prior_fingerprints:
        raise DuplicateVideoPrompt("重试提示词与之前完全相同，已阻止重复扣费")
    return fingerprint


def qc_repair_directive(flags: Iterable[str], submission_attempt: int) -> str:
    if submission_attempt not in (1, 2, 3):
        raise ValueError("每个镜头最多允许 3 次视频提交")
    if submission_attempt == 1:
        return ""

    flag_set = {str(flag) for flag in flags}
    directives = [f"CRITICAL QC ATTEMPT {submission_attempt}/3:"]
    if "extra_faces" in flag_set or "unexpected_face" in flag_set:
        directives.append(
            "no entrances, no background people, no crowds, and no human reflections"
        )
    if "face_drift" in flag_set or "low_face_similarity" in flag_set:
        directives.append(
            "preserve facial proportions, hairstyle, glasses, and outfit with "
            "controlled micro-motion"
        )
    if "missing_face" in flag_set or "face_count_mismatch" in flag_set:
        directives.append("keep every expected face visible and unobstructed")
    if len(directives) == 1:
        directives.append("strictly preserve the expected cast identities and person count")
    if submission_attempt == 3:
        directives.append(
            "locked camera, still background, centered expected cast, minimal motion"
        )
    return " ".join(directives) + "."


def _cast_directive(cast_names: Iterable[str]) -> str:
    names: list[str] = []
    for raw_name in cast_names:
        name = _text(raw_name)[:80]
        if name and name not in names:
            names.append(name)
    names = names[:4]
    if not names:
        return "CRITICAL CAST: do not add any unrequested person or background actor."
    joined = ", ".join(names)
    noun = "person" if len(names) == 1 else "people"
    return (
        f"CRITICAL CAST: exactly {len(names)} visible {noun}: {joined}; "
        "no extra people, no background actors, and no off-screen person may enter."
    )


def build_prioritized_video_prompt(
    *,
    base_prompt: str,
    vertical_directive: str,
    cast_names: Iterable[str] = (),
    action: str = "",
    qc_flags: Iterable[str] = (),
    submission_attempt: int = 1,
    limit: int = DEFAULT_VIDEO_PROMPT_LIMIT,
    motion_directive: str = "",
) -> str:
    """Build a prompt whose low-priority remainder is truncated before constraints."""
    if submission_attempt not in (1, 2, 3):
        raise ValueError("每个镜头最多允许 3 次视频提交")
    if limit <= 0:
        raise ValueError("视频提示词长度上限必须大于 0")

    vertical = _text(vertical_directive)
    repair = qc_repair_directive(qc_flags, submission_attempt)
    cast = _cast_directive(cast_names)
    action_text = _text(action)[:320]
    action_directive = f"CRITICAL ACTION: {action_text}." if action_text else ""
    # 运动量下限分句（见 services/motion_floor.py）。必须进 critical 段：
    # 放进 remainder 会被 limit 截掉，那就等于没加。
    #
    # 但 QC 第 3 次提交的修复指令明确要求 "minimal motion"（见 qc_repair_directive）——
    # 那是最后一线，宁可控住画面崩坏，也不追帧差。两者直接冲突，所以第 3 次提交
    # 一律不加运动分句。前两次重试与首次提交照常加。
    motion = _text(motion_directive) if submission_attempt < 3 else ""

    critical_sections = [
        vertical,
        motion,
        repair,
        cast,
        action_directive,
        SILENT_SOURCE_DIRECTIVE,
    ]
    critical = " ".join(section for section in critical_sections if section)
    if len(critical) > limit:
        raise ValueError("关键视频提示词超过 1800 字符，请缩短角色名或镜头动作")

    remainder = _text(base_prompt)
    for duplicate in (vertical, SILENT_SOURCE_DIRECTIVE, motion):
        if duplicate:
            remainder = _text(remainder.replace(duplicate, " "))
    if not remainder:
        return critical

    available = limit - len(critical) - 1
    if available <= 0:
        return critical
    return f"{critical} {remainder[:available].rstrip()}".rstrip()


__all__ = [
    "DEFAULT_VIDEO_PROMPT_LIMIT",
    "DuplicateVideoPrompt",
    "SILENT_SOURCE_DIRECTIVE",
    "build_prioritized_video_prompt",
    "ensure_distinct_prompt",
    "prompt_fingerprint",
    "qc_repair_directive",
]

# 关于 ``motion_directive``：该参数承载 ``services/motion_floor.py`` 产出的主体动作分句，
# 排位在 ``vertical`` 之后、``repair`` 之前 —— 高于重试修正与角色约束。
# 理由是它解决的是**必现缺陷**（近静止帧），而 repair/cast 针对的是**偶发缺陷**。
# 两者冲突时（QC 第 3 次提交要求 "minimal motion"）运动量让路，见 motion_floor 的档位说明。
