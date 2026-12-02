"""生图失败自动诊断 + 重试决策树（借鉴规划 #2）。

三段式流水线，全部为确定性规则，零 LLM 调用、不读图片像素：

1. ``classify_failure``：根据 quality_flags / quality_score / 文件元信息诊断失败类型
2. ``decide_action``：根据失败类型 + 已尝试次数走决策矩阵，输出下一步行动
3. ``rewrite_prompt``：把对应改写策略注入原 prompt，产出可直接重试的新 prompt

可选集成 ``sequence_state.mark_clip_rejected`` 记录失败次数（防循环依赖，导入失败时静默降级）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional


class FailureType(str, Enum):
    """生图失败的6类诊断结果"""

    HAND_EXTRA = "HAND_EXTRA"  # 多余手/头/肢体
    FACE_DRIFT = "FACE_DRIFT"  # 角色脸变形
    STYLE_BLEED = "STYLE_BLEED"  # 风格混入（动漫出真人，或反之）
    TEXT_GIBBERISH = "TEXT_GIBBERISH"  # 乱码文字
    COMPOSITION_WRONG = "COMPOSITION_WRONG"  # 双人构图冲突（重复角色/缺脸）
    BLUR_OR_NO_SUBJECT = "BLUR_OR_NO_SUBJECT"  # 模糊/无主体
    UNCLEAR = "UNCLEAR"  # 无法诊断


class ActionType(str, Enum):
    """4 种重试行动"""

    REWRITE_PROMPT = "REWRITE_PROMPT"  # 第1次：改写prompt
    CHANGE_REFERENCE = "CHANGE_REFERENCE"  # 第2次：换参考图
    SPLIT_INTO_TWO_SHOTS = "SPLIT_INTO_TWO_SHOTS"  # 第3次：拆成两镜
    FLAG_HUMAN_REVIEW = "FLAG_HUMAN_REVIEW"  # 第4次+：标人工


@dataclass
class FailureSignal:
    """失败信号聚合（来自 quality 检查 + 文件大小 + 用户反馈）"""

    failure_type: FailureType
    confidence: float  # 0..1
    details: str  # 诊断证据，例如 "检测到 3 只手"


@dataclass
class RetryDecision:
    """一次重试决策的结果"""

    action: ActionType
    rewrite_strategy: Optional[str] = None  # 当 action=REWRITE_PROMPT 时填
    new_reference_path: Optional[str] = None  # 当 action=CHANGE_REFERENCE 时填
    human_review_reason: Optional[str] = None  # 当 action=FLAG_HUMAN_REVIEW 时填
    attempt_no: int = 1


# quality_flag → (FailureType, confidence)，按声明顺序即优先级匹配
_FLAG_RULES: list[tuple[frozenset[str], FailureType, float]] = [
    (frozenset({"extra_limbs", "extra_hands"}), FailureType.HAND_EXTRA, 0.9),
    (frozenset({"face_drift", "low_face_similarity"}), FailureType.FACE_DRIFT, 0.85),
    (frozenset({"style_mismatch", "live_action_in_manga"}), FailureType.STYLE_BLEED, 0.9),
    (frozenset({"text_gibberish", "unreadable_text"}), FailureType.TEXT_GIBBERISH, 0.8),
    (frozenset({"duplicate_character", "missing_face"}), FailureType.COMPOSITION_WRONG, 0.85),
    (frozenset({"blur", "no_clear_subject"}), FailureType.BLUR_OR_NO_SUBJECT, 0.8),
]


def classify_failure(
    image_path: Optional[Path] = None,
    image_url: Optional[str] = None,
    quality_score: Optional[float] = None,
    quality_flags: Optional[list[str]] = None,
) -> FailureSignal:
    """根据 quality 标志位 + 图片元信息推断失败类型。

    规则（按优先级匹配）：
    1. quality_flags 含 'extra_limbs' / 'extra_hands' → HAND_EXTRA (conf=0.9)
    2. quality_flags 含 'face_drift' / 'low_face_similarity' → FACE_DRIFT (conf=0.85)
    3. quality_flags 含 'style_mismatch' / 'live_action_in_manga' → STYLE_BLEED (conf=0.9)
    4. quality_flags 含 'text_gibberish' / 'unreadable_text' → TEXT_GIBBERISH (conf=0.8)
    5. quality_flags 含 'duplicate_character' / 'missing_face' → COMPOSITION_WRONG (conf=0.85)
    6. quality_flags 含 'blur' / 'no_clear_subject' → BLUR_OR_NO_SUBJECT (conf=0.8)
    7. quality_score < 0.5 且无 flags → BLUR_OR_NO_SUBJECT (conf=0.6)
    8. 其他 → UNCLEAR (conf=0.3)

    参数 image_path / image_url 暂时只用于元信息（文件大小等），不强制读像素。
    """
    flags = {f.strip().lower() for f in (quality_flags or []) if f and f.strip()}

    for rule_flags, failure_type, confidence in _FLAG_RULES:
        matched = flags & rule_flags
        if matched:
            return FailureSignal(
                failure_type=failure_type,
                confidence=confidence,
                details=f"quality_flags 命中: {', '.join(sorted(matched))}",
            )

    meta_parts: list[str] = []
    if image_path is not None:
        path = Path(image_path)
        if path.exists():
            size = path.stat().st_size
            meta_parts.append(f"文件大小 {size} 字节")
            if size == 0:
                return FailureSignal(
                    failure_type=FailureType.BLUR_OR_NO_SUBJECT,
                    confidence=0.7,
                    details=f"图片文件为空（{path.name}）",
                )
        else:
            meta_parts.append(f"文件不存在（{path}）")
    if image_url:
        meta_parts.append(f"image_url={image_url}")

    if quality_score is not None and quality_score < 0.5:
        return FailureSignal(
            failure_type=FailureType.BLUR_OR_NO_SUBJECT,
            confidence=0.6,
            details=f"quality_score={quality_score:.2f} 低于 0.5 且无明确 flags",
        )

    detail = "无可用诊断信号"
    if meta_parts:
        detail += "；" + "；".join(meta_parts)
    return FailureSignal(
        failure_type=FailureType.UNCLEAR,
        confidence=0.3,
        details=detail,
    )


# 第2次换参考图的失败类型
_CHANGE_REFERENCE_TYPES = frozenset({FailureType.FACE_DRIFT, FailureType.STYLE_BLEED})
# 第3次拆镜的失败类型
_SPLIT_TYPES = frozenset({FailureType.COMPOSITION_WRONG})


def decide_action(
    failure: FailureSignal,
    attempt_count: int,
    max_attempts: int = 4,
) -> RetryDecision:
    """根据失败类型 + 已尝试次数，返回下一步行动。

    决策矩阵（横：attempt_count 1..4，纵：failure_type）：

    - 第1次：所有 failure 一律 REWRITE_PROMPT
    - 第2次：FACE_DRIFT / STYLE_BLEED 换参考图（CHANGE_REFERENCE），其他继续 REWRITE_PROMPT
    - 第3次：COMPOSITION_WRONG 拆镜（SPLIT_INTO_TWO_SHOTS），其他继续上一步的行动
    - 第4次及以上：一律 FLAG_HUMAN_REVIEW

    同时：
    - attempt_count > max_attempts → 直接 FLAG_HUMAN_REVIEW
    - confidence < 0.5 时降级：第3次以内直接 SPLIT_INTO_TWO_SHOTS，否则 FLAG_HUMAN_REVIEW
    """
    if attempt_count > max_attempts:
        return RetryDecision(
            action=ActionType.FLAG_HUMAN_REVIEW,
            human_review_reason=(
                f"重试次数已超上限（attempt={attempt_count} > max={max_attempts}），"
                f"失败类型 {failure.failure_type.value}"
            ),
            attempt_no=attempt_count,
        )

    if failure.confidence < 0.5:
        if attempt_count < 3:
            return RetryDecision(
                action=ActionType.SPLIT_INTO_TWO_SHOTS,
                attempt_no=attempt_count,
            )
        return RetryDecision(
            action=ActionType.FLAG_HUMAN_REVIEW,
            human_review_reason=(
                f"诊断置信度过低（{failure.confidence:.2f}），无法自动决策：{failure.details}"
            ),
            attempt_no=attempt_count,
        )

    if attempt_count >= 4:
        return RetryDecision(
            action=ActionType.FLAG_HUMAN_REVIEW,
            human_review_reason=(
                f"连续 {attempt_count - 1} 次自动重试未通过，失败类型 {failure.failure_type.value}"
            ),
            attempt_no=attempt_count,
        )

    if attempt_count == 3 and failure.failure_type in _SPLIT_TYPES:
        return RetryDecision(
            action=ActionType.SPLIT_INTO_TWO_SHOTS,
            attempt_no=attempt_count,
        )

    if attempt_count >= 2 and failure.failure_type in _CHANGE_REFERENCE_TYPES:
        return RetryDecision(
            action=ActionType.CHANGE_REFERENCE,
            attempt_no=attempt_count,
        )

    return RetryDecision(
        action=ActionType.REWRITE_PROMPT,
        rewrite_strategy=REWRITE_STRATEGIES[failure.failure_type],
        attempt_no=attempt_count,
    )


REWRITE_STRATEGIES: dict[FailureType, str] = {
    FailureType.HAND_EXTRA: (
        "在 negative 加 'extra hands, extra limbs, mutated hands, "
        "fused fingers, duplicate arms'；"
        "在 positive 强调 'anatomically correct hands, five fingers each hand'"
    ),
    FailureType.FACE_DRIFT: (
        "强制注入角色圣经 face_id 和 reference 标签；"
        "在 positive 加 'consistent facial features with character_sheet, "
        "same face shape, same eye color'"
    ),
    FailureType.STYLE_BLEED: (
        "在 prompt 前缀强制 style 关键词，例如 manhua 项目加 '国漫彩漫风格'；"
        "在 negative 加与当前 style 相反的词，如 manhua 加 'photorealistic, live action'"
    ),
    FailureType.TEXT_GIBBERISH: (
        "避免在画面里出现具体文字，改用 'no text, no letters, no watermark, blank signage'；"
        "需要字幕时改用后期 burn_subtitles，不让生图模型生成文字"
    ),
    FailureType.COMPOSITION_WRONG: (
        "重新声明 focus_actor 在前景、第二角色在后景；"
        "在 prompt 加 'only one instance of {focus_actor}, no duplicate, no mirror reflection'"
    ),
    FailureType.BLUR_OR_NO_SUBJECT: (
        "明确主体站位，加 'clear focal point, sharp focus on {focus_actor}, "
        "detailed background but not dominant'；"
        "检查 aspect_ratio 是否匹配"
    ),
    FailureType.UNCLEAR: "做保守改写：强化主次、加风格锚点，不做激进修改",
}

# style → (STYLE_BLEED 时的风格锚点, 需排斥的对立风格词)
_STYLE_ANCHORS: dict[str, tuple[str, str]] = {
    "manhua": ("国漫彩漫风格", "photorealistic, live action, realistic photo"),
    "anime": ("anime style, cel shading", "photorealistic, live action, 3d render"),
    "realistic": ("photorealistic, cinematic lighting", "anime, cartoon, illustration"),
}

# failure type → (注入 positive 的关键词, 注入 negative 的关键词)
_REWRITE_TOKENS: dict[FailureType, tuple[str, str]] = {
    FailureType.HAND_EXTRA: (
        "anatomically correct hands, five fingers each hand",
        "extra hands, extra limbs, mutated hands, fused fingers, duplicate arms",
    ),
    FailureType.FACE_DRIFT: (
        "consistent facial features with character_sheet, same face shape, same eye color",
        "face drift, deformed face, inconsistent face",
    ),
    FailureType.TEXT_GIBBERISH: (
        "blank signage",
        "no text, no letters, no watermark, gibberish text",
    ),
    FailureType.COMPOSITION_WRONG: (
        "{focus_actor} in foreground, secondary character in background, "
        "only one instance of {focus_actor}",
        "duplicate character, no duplicate, no mirror reflection, missing face",
    ),
    FailureType.BLUR_OR_NO_SUBJECT: (
        "clear focal point, sharp focus on {focus_actor}, "
        "detailed background but not dominant",
        "blurry, out of focus, no clear subject",
    ),
    FailureType.UNCLEAR: (
        "clear subject hierarchy, consistent style anchor",
        "low quality, artifacts",
    ),
}


def rewrite_prompt(
    original_prompt: str,
    failure: FailureSignal,
    style: str = "manhua",
    focus_actor: Optional[str] = None,
) -> str:
    """Append only retry-positive tokens to the original prompt."""
    positive = retry_positive_prompt(failure, style=style, focus_actor=focus_actor)
    return f"{original_prompt.rstrip().rstrip(',')}, {positive}"


def retry_positive_prompt(
    failure: FailureSignal,
    style: str = "manhua",
    focus_actor: Optional[str] = None,
) -> str:
    """Return retry-only positive tokens for final priority-aware composition."""
    positive, _ = _rewrite_tokens(failure, style=style, focus_actor=focus_actor)
    return positive


def retry_negative_prompt(
    failure: FailureSignal,
    style: str = "manhua",
    focus_actor: Optional[str] = None,
) -> str:
    """Return retry-only negative tokens for a structured provider control."""
    _, negative = _rewrite_tokens(failure, style=style, focus_actor=focus_actor)
    return negative


def _rewrite_tokens(
    failure: FailureSignal,
    *,
    style: str,
    focus_actor: Optional[str],
) -> tuple[str, str]:
    """Resolve positive/negative retry tokens without combining their channels."""
    if failure.failure_type is FailureType.STYLE_BLEED:
        anchor, opposite = _STYLE_ANCHORS.get(
            style.strip().lower(),
            (f"consistent {style} style", "off-style elements, mixed style"),
        )
        positive, negative = anchor, opposite
    else:
        positive, negative = _REWRITE_TOKENS[failure.failure_type]

    actor = focus_actor or "main character"
    positive = positive.replace("{focus_actor}", actor)
    negative = negative.replace("{focus_actor}", actor)
    return positive, negative


def record_failure(episode_id: int, shot_no: int, failure: FailureSignal) -> bool:
    """可选集成：把失败写入 sequence_state（借鉴 #1）。

    sequence_state 不可用（循环依赖 / 未初始化 episode）时静默降级，返回 False。
    """
    try:
        from .sequence_state import mark_clip_rejected
    except ImportError:
        return False
    try:
        mark_clip_rejected(episode_id, shot_no, failure.failure_type.value)
    except RuntimeError:
        return False
    return True
