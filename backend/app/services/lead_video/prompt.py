"""把 LeadShot 编译为首帧描述及图生视频指令。

两种提示词共享分镜的人物、构图与调色预设。动作校验器在提交给视频供应商前
处理并行动作和幅度词，提示词编译本身不需要访问模型或数据库。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..motion_floor import ensure_motion_floor
from .film_grade import DEFAULT_FILM_PRESET, FILM_PRESETS, resolve_preset

# 首帧注入的格式标记：让流水线能识别"这已经是编译过的引流提示词"，避免重复编译
LEAD_PROMPT_V1 = "LEAD_VIDEO_PROMPT_V1"

Aspect = Literal["9:16", "16:9", "1:1"]
ASPECT_LABEL: dict[str, str] = {
    "9:16": "竖屏 9:16（抖音/视频号/快手投放）",
    "16:9": "横屏 16:9（B站/西瓜）",
    "1:1": "方形 1:1（朋友圈/小红书）",
}

# ── 动作幅度词白名单 / 黑名单（硬约束 2）──
MAGNITUDE_OK: tuple[str, ...] = ("缓慢", "轻微", "微微", "轻轻", "极缓", "渐渐")
MAGNITUDE_BAD: tuple[str, ...] = (
    "快速", "迅速", "急促", "大幅", "剧烈", "猛地", "飞快", "猛烈",
)
# 复合动作连接词：出现即说明一镜塞了多个动作，i2v 阶段必崩
COMPOUND_MARKERS: tuple[str, ...] = ("一边", "同时", "一边…一边", "接着又", "然后立刻")

# 影视化词：与 film_grade 的 preset 语义对齐
CINEMA_LOOK: dict[str, str] = {
    "cinematic_warm": "中间调偏琥珀色，人物朝光的一侧比背景亮，轮廓之外逐渐虚焦，暗部带细颗粒",
    "cinematic_teal": "暗部偏青，受光皮肤保持温暖，焦点落在主体，背景反差低于人物",
    "cinematic_ink": "用青灰明暗层次区分远近，轮廓柔和，亮部保留纸面纹理",
    "cinematic_natural": "按现场光源还原肤色，保留织物细节，焦平面接近人物眼睛",
}

# side 由编辑器传入，用来给字幕保留另一侧的可用区域。
NEGATIVE_SPACE_CLAUSE = (
    "按单主体取景，将人物放在画面{side}三分之一处。"
    "人物对侧为字幕保留大面积空白，用环境原有的颜色形成大面积负空间"
)

# 供支持 negative_prompt 的供应商使用。
LEAD_NEGATIVE_PROMPT = (
    "cluttered background, duplicated subject, distorted facial proportions, "
    "objects intersecting fingers, detached limbs, deformed fingers, "
    "overlaid captions, visible branding, crowded frame, 多主体, 与场景年代不符的陈设"
)


class LeadPromptError(ValueError):
    """提示词参数非法。"""


@dataclass
class LeadShot:
    """一条引流片里的一镜。"""

    index: int
    duration_sec: float
    # 画面：只写"看得见的东西"，不写形容词（"唯美/治愈"模型无法定位到像素）
    subject: str          # 谁：年龄 + 性别 + 服装材质
    location: str         # 在哪
    action: str           # 一个微动作
    # 叙事
    narration: str = ""   # 旁白/字幕
    side: Literal["左", "右"] = "右"
    prop: str = ""        # 只允许一件，且优先"不占手"
    shot_type: str = "中景"


@dataclass
class LeadVideoBrief:
    """单条引流视频的完整需求。"""

    theme: str                              # 题材，如「中式田园」
    hook: str                               # 前 3 秒钩子（决定完播率）
    film_preset: str = DEFAULT_FILM_PRESET
    aspect: Aspect = "9:16"
    duration_sec: int = 30
    shot_count: int = 5
    cta: str = ""                           # 结尾引导语（引流转化）
    style_note: str = ""                    # 题材风格补充，如「1950 年代南方乡村」
    shots: list[LeadShot] = field(default_factory=list)


def normalize_action(action: str) -> str:
    """把 LLM 自由发挥的动作描述**清洗成合规**的单一微动作。

    为什么需要：提示词里的硬约束 LLM 不会严格守（实测 minimax 第 1 镜就给了
    没有幅度词的动作）。此时**必须归一化而不是拒绝** —— 一次拒绝会让整条片子
    失败。归一化规则：

      1. 复合动作只留第一个分句（"一边转身一边抬手" → "转身"）
      2. 顿号/逗号后的附加动作切掉，只留主干
      3. 大幅词降级（快速→缓慢、剧烈→轻微…）
      4. 仍缺幅度词则前缀"缓慢"
      5. 超长截断到 40 字

    归一化后仍由 `check_action` 兜底校验（防御性）。
    """
    text = (action or "").strip().strip("。；;，,、 ")
    if not text:
        return "缓慢转头看向远处"

    # 1) 复合动作：取第一个"有实质内容"的分句
    #    注意不能只 replace 掉标记词 —— 那样后半句的动作会残留
    #    （"一边缓慢转身一边轻轻抬头" → "缓慢转身轻轻抬头"，还是复合动作）
    for marker in ("一边", "同时", "接着又", "然后立刻", "随即"):
        if marker in text:
            parts = [
                p.strip("，,、 ") for p in text.split(marker) if p.strip("，,、 ")
            ]
            candidate = next((p for p in parts if len(p) >= 4), "")
            text = candidate or text.replace(marker, "")
            break

    # 2) 切掉附加动作，只留主干
    for sep in ("，", ",", "；", ";", "。"):
        if sep in text:
            head = text.split(sep)[0].strip()
            if len(head) >= 4:
                text = head
                break

    # 3) 大幅词降级
    for bad, good in (
        ("快速", "缓慢"), ("迅速", "缓慢"), ("急促", "缓慢"),
        ("大幅", "轻微"), ("剧烈", "轻微"), ("猛地", "轻微"),
        ("飞快", "缓慢"), ("猛烈", "轻微"), ("大幅度的", "轻微的"),
    ):
        text = text.replace(bad, good)

    # 4) 缺幅度词则补
    if not any(w in text for w in MAGNITUDE_OK):
        text = "缓慢" + text

    # 5) 超长截断
    if len(text) > 40:
        text = text[:40].rstrip("，,、 ") or "缓慢转头看向远处"

    return text


def check_action(action: str) -> list[str]:
    """校验一个动作描述，返回问题列表（空列表 = 通过）。

    这是"一镜一个微动作"的执行器 —— 不做提示词，只做拦截。
    """
    problems: list[str] = []
    text = (action or "").strip()
    if not text:
        problems.append("动作描述为空：i2v 没有动作会退化成静止图（幻灯片感）")
        return problems

    bad = [w for w in MAGNITUDE_BAD if w in text]
    if bad:
        problems.append(
            f"动作幅度词过大 {bad}：改用 {'/'.join(MAGNITUDE_OK[:4])} 类词，"
            "大幅运动会撕裂面部与肢体"
        )

    compound = [w for w in COMPOUND_MARKERS if w in text]
    if compound:
        problems.append(
            f"检测到复合动作 {compound}：一镜只能给一个微动作，"
            "请拆成两镜或用顿号顺承单一动作"
        )

    if not any(w in text for w in MAGNITUDE_OK):
        problems.append(
            f"缺少幅度限定词：请显式加上 {'/'.join(MAGNITUDE_OK[:4])} 之一，"
            "否则模型自行发挥成大幅度动作"
        )

    if len(text) > 60:
        problems.append(f"动作描述过长（{len(text)} 字 > 60）：细节越多越崩，删到主干")
    return problems


def validate_brief(brief: LeadVideoBrief) -> None:
    """一次性校验，失败抛异常（不要半路才炸）。"""
    if not (brief.theme or "").strip():
        raise LeadPromptError("theme 不能为空")
    if not (brief.hook or "").strip():
        raise LeadPromptError("hook 不能为空：没有钩子就不是引流视频")
    resolve_preset(brief.film_preset)  # 未知 preset 在这里就失败
    if brief.aspect not in ASPECT_LABEL:
        raise LeadPromptError(
            f"aspect 非法: {brief.aspect!r}，可选: {', '.join(ASPECT_LABEL)}"
        )
    if not 8 <= brief.duration_sec <= 90:
        raise LeadPromptError(
            f"duration_sec 应为 8-90 秒（单条引流片），收到 {brief.duration_sec}"
        )
    if not 3 <= brief.shot_count <= 8:
        raise LeadPromptError(
            f"shot_count 应为 3-8 镜（单条引流片），收到 {brief.shot_count}"
        )
    if brief.shots and len(brief.shots) != brief.shot_count:
        raise LeadPromptError(
            f"shots 数量({len(brief.shots)}) 与 shot_count({brief.shot_count}) 不一致"
        )
    for shot in brief.shots:
        problems = check_action(shot.action)
        if problems:
            raise LeadPromptError(
                f"第 {shot.index} 镜动作不合规：\n  - " + "\n  - ".join(problems)
            )


def build_first_frame_prompt(shot: LeadShot, brief: LeadVideoBrief) -> str:
    """生图（首帧）提示词。留白约束写死，不交给调用方自由发挥。"""
    preset = resolve_preset(brief.film_preset)
    style = (brief.style_note or brief.theme).strip()
    parts: list[str] = []
    parts.append(f"{shot.subject}，在{shot.location}")
    parts.append(NEGATIVE_SPACE_CLAUSE.format(side=shot.side))
    if shot.prop:
        parts.append(_prop_clause(shot.prop))
    else:
        parts.append("双手自然垂放，无手持道具")
    parts.append(f"{shot.shot_type}")
    parts.append("固定机位")
    if style:
        parts.append(style)
    parts.append(CINEMA_LOOK[preset.name])
    parts.append("按 4K 首帧细节绘制，眼睛留在焦点内，服装和皮肤边缘清楚，四肢与身体的连接合理")
    return "，".join(p for p in parts if p)


def build_i2v_prompt(shot: LeadShot, brief: LeadVideoBrief) -> str:
    """图生视频提示词。只给一个微动作 + 固定机位。

    末尾过一道 ``ensure_motion_floor``：本模块的 ``check_action`` 只拦「动得太狠」，
    不拦「根本没动」。若 ``shot.action`` 在 ``MOTION_FLOOR`` 词表外（如「蹲在车轮旁
    检查轮胎」），视觉结果可能是人物像素几乎不变 —— 那时补一个主体动作分句。
    已有主体动作的镜头原样返回（幂等），见 ``services/motion_floor.py``。
    """
    preset = resolve_preset(brief.film_preset)
    look = CINEMA_LOOK[preset.name]
    parts = [
        f"【{LEAD_PROMPT_V1}】",
        f"单一微动作：{shot.action.strip()}",
        "动作幅度极小，保持人物位置与构图不变，镜头固定不动",
        f"光影随环境自然流动（{look}）",
        "人物五官与身体结构保持稳定不变形，画面无抖动",
    ]
    return ensure_motion_floor("；".join(parts), action_hint=shot.action.strip())


def build_negative_prompt(brief: LeadVideoBrief | None = None) -> str:
    """通用结构类负面词（不堆形容词）。"""
    return LEAD_NEGATIVE_PROMPT


def _prop_clause(prop: str) -> str:
    """将单件道具的摆放说明与人物姿势合并。"""
    p = prop.strip()
    if not p:
        return ""
    if any(k in p for k in ("搁", "放", "挂", "挎", "靠", "置于", "摆在")):
        return f"{p}（道具不占手）"
    if "手持" in p or "拿着" in p or "提着" in p:
        return (
            f"{p}。握持三要素应在首帧中可见：物体的重心由手掌承托，"
            "拇指与其余指尖接触不同位置，虎口朝向与把手的角度一致"
        )
    return f"{p}放在人物身旁的支撑面上，位置清楚且不占手"


def summarize(brief: LeadVideoBrief) -> dict:
    """给前端 / 日志用的摘要。"""
    preset = resolve_preset(brief.film_preset)
    return {
        "theme": brief.theme,
        "hook": brief.hook,
        "film_preset": preset.name,
        "film_preset_display": preset.display_name,
        "aspect": brief.aspect,
        "aspect_label": ASPECT_LABEL[brief.aspect],
        "duration_sec": brief.duration_sec,
        "shot_count": brief.shot_count,
        "cta": brief.cta,
        "all_presets": list(FILM_PRESETS),
    }
