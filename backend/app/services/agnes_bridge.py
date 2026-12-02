"""
Storyboard → Agnes Video 2.5 三段式提示词 适配器。

把 DramaForge 的分镜字段（shot_type / movement / action / dialogue /
description / duration / sound_effect / characters）编译成飞书模板指南
定义的三段式结构：

    【参考素材说明】@图片N 作为人物参考...
    【核心创意】N秒，画幅，主体，在地点，事件。风格。
    【画面过程描述】时间轴分段 + 反向约束

产物以 AGNES_PROMPT_V1 开头，供 video.py 识别并跳过旧版截断链路。

设计原则：
- 纯函数、无 DB 依赖（角色名由调用方传入），便于单测。
- 未知的 shot_type / movement 走安全兜底，绝不抛错中断出片。
- 产物长度受控（默认 ≤ 1400 字符），给 CRITICAL 约束留够预算。
"""

from __future__ import annotations

import re

from .agnes_prompt import (
    AgnesPromptRequest,
    Material,
    Shot,
)


# 供 video.py 识别的格式标记
AGNES_PROMPT_V1 = "AGNES_PROMPT_V1"

# 三段式本体长度预算（给 CRITICAL 竖屏/演员/静音约束留出剩余空间）
DEFAULT_AGNES_BODY_LIMIT = 1400

# 无关联角色时的主体占位符。
# 此时不写出「主体为...」（动作描述里已含主体），避免「主体为主角」这类空洞表述。
_PLACEHOLDER_LEAD = "主角"


# ──────────────────────────────────────────────────────────────────────
# 字段值域映射：把 DramaForge / 上游 LLM 的松散取值收敛到 Agnes 白名单
# ──────────────────────────────────────────────────────────────────────

_SCALE_MAP: dict[str, str] = {
    # 中文
    "大远景": "大远景", "远景": "远景", "全景": "全景", "中全景": "中全景",
    "中景": "中景", "中近景": "中近景", "近景": "近景",
    "特写": "特写", "大特写": "大特写",
    # 英文 / 常见别名
    "extreme long shot": "大远景", "long shot": "远景", "wide shot": "全景",
    "full shot": "全景", "medium wide": "中全景", "medium shot": "中景",
    "medium close": "中近景", "medium close-up": "中近景", "close shot": "近景",
    "close-up": "近景", "closeup": "近景", "extreme close-up": "特写",
    "ecu": "大特写",
}

_CAMERA_MAP: dict[str, str] = {
    # 中文（DramaForge movement 字段）
    "固定": "固定", "静止": "固定", "推": "推进", "推进": "推进", "前推": "前推",
    "拉": "拉远", "拉远": "拉远", "后拉": "后拉",
    "摇": "横移", "横移": "横移", "移": "横移",
    "跟": "跟拍", "跟拍": "跟拍", "侧向跟拍": "侧向跟拍",
    "升降": "升降", "环绕": "环绕", "航拍": "航拍", "手持": "手持",
    "推拉": "推拉", "一镜到底": "一镜到底",
    # 英文
    "static": "固定", "still": "固定", "push": "推进", "push in": "推进",
    "dolly in": "推进", "pull": "拉远", "pull out": "拉远", "dolly out": "拉远",
    "pan": "横移", "track": "跟拍", "tracking": "跟拍", "follow": "跟拍",
    "crane": "升降", "orbit": "环绕", "aerial": "航拍", "drone": "航拍",
    "handheld": "手持", "zoom in": "推进", "zoom out": "拉远",
}

_ASPECT_LABEL = {"9:16": "竖版", "16:9": "横版", "1:1": "方形"}


def normalize_scale(raw: str | None) -> str:
    """把任意镜别取值收敛为 Agnes 白名单值，未知则兜底「中景」。"""
    text = _text(raw)
    if not text:
        return "中景"
    if text in _SCALE_MAP:
        return _SCALE_MAP[text]
    lowered = text.lower()
    if lowered in _SCALE_MAP:
        return _SCALE_MAP[lowered]
    # 包含关系兜底："中景镜头" → 中景
    for key, value in _SCALE_MAP.items():
        if len(key) >= 2 and key in text:
            return value
    return "中景"


def normalize_camera(raw: str | None) -> str:
    """把任意运镜取值收敛为 Agnes 白名单值，未知则兜底「固定」。"""
    text = _text(raw)
    if not text:
        return "固定"
    if text in _CAMERA_MAP:
        return _CAMERA_MAP[text]
    lowered = text.lower()
    if lowered in _CAMERA_MAP:
        return _CAMERA_MAP[lowered]
    for key, value in _CAMERA_MAP.items():
        if len(key) >= 2 and key in text:
            return value
    return "固定"


def _text(value: object) -> str:
    return " ".join(str(value or "").split())


# ──────────────────────────────────────────────────────────────────────
# 核心创意抽取
# ──────────────────────────────────────────────────────────────────────

_LOCATION_PATTERN = re.compile(
    r"(?:在|位于|处于)([^，。；,;]{2,20}?)(?:，|。|；|,|;|$)"
)
# 以方位词结尾的片段是位置补语（"大理石上"、"心里"），不是地点
_LOCATION_TAIL_STOP = (
    "上", "里", "中", "下", "内", "外", "旁", "边", "前", "后", "间",
    "手里", "心里", "眼里", "嘴上",
)
# 地点候选里出现的动作短语；命中则截断，只保留前面的地点部分
_LOCATION_ACTIONS = (
    "踏在", "走出", "走进", "站在", "坐在", "看着", "听到", "说着",
    "拿着", "推开", "转过", "跑向", "冲向", "抬起头", "低下头",
    "检查", "等人", "等候", "对峙", "聊天", "说话", "相遇", "放在", "睡了",
)


def _trim_action_tail(candidate: str) -> str:
    """截断候选中的动作短语，只保留前面的地点部分。

    「修车铺门口检查轮胎」→「修车铺门口」
    「火车站等人」→「火车站」
    """
    cut = len(candidate)
    for action in _LOCATION_ACTIONS:
        idx = candidate.find(action)
        if 0 <= idx < cut:
            cut = idx
    return candidate[:cut].strip()


def _looks_like_location(candidate: str) -> bool:
    """过滤位置补语，只保留像地点的候选。"""
    text = candidate.strip()
    if len(text) < 2 or len(text) > 20:
        return False
    if text.endswith(_LOCATION_TAIL_STOP):
        return False
    return True


def _first_clause_location(description: str) -> str:
    """兜底：取第一个分句并剥离修饰性前缀（如「熙熙攘攘的」）。"""
    first = re.split(r"[，。,;；]", _text(description), maxsplit=1)[0].strip()
    first = _trim_action_tail(first)
    if not first or not _looks_like_location(first):
        return ""
    # 剥掉开头的形容词：叠词 + 的 / 单字修饰 + 的
    stripped = re.sub(r"^[\u4e00-\u9fa5]{1,6}的", "", first)
    return stripped or first


def _extract_location(description: str, explicit: str | None = None) -> str:
    """从画面描述里抽地点；抽不到就返回显式值或空。"""
    if explicit:
        return _text(explicit)
    text = _text(description)
    if not text:
        return ""
    # 逐个候选校验，取第一个像地点的
    for match in _LOCATION_PATTERN.finditer(text):
        candidate = _trim_action_tail(match.group(1).strip())
        if _looks_like_location(candidate):
            return candidate
    # 兜底：第一个分句常是地点短语
    return _first_clause_location(text)


def _clamp(text: str, limit: int) -> str:
    """按句读边界安全截断，保证不切碎语义。"""
    text = _text(text)
    if len(text) <= limit:
        return text
    window = text[:limit]
    for sep in ("。", "；", "，", "!", "?", "！", "？", " "):
        idx = window.rfind(sep)
        if idx >= limit // 2:
            return window[: idx + 1].strip()
    return window.strip()


# ──────────────────────────────────────────────────────────────────────
# 主入口
# ──────────────────────────────────────────────────────────────────────

def storyboard_to_agnes_request(
    *,
    shot_number: int,
    shot_type: str | None,
    movement: str | None,
    action: str | None,
    dialogue: str | None,
    description: str | None,
    duration: float,
    sound_effect: str | None = None,
    character_names: list[str] | None = None,
    protagonist: str | None = None,
    location: str | None = None,
    scene_hint: str | None = None,
    style: str = "写实电影质感",
    aspect_ratio: str = "9:16",
    is_one_cut: bool = False,
    no_bgm: bool = True,
    no_readable_text: bool = True,
) -> AgnesPromptRequest:
    """
    把单个分镜的字段编译为 AgnesPromptRequest。

    纯函数：不查库。角色名 / 主角名 / 场景提示由调用方传入。
    """
    names = [n for n in (character_names or []) if _text(n)]
    lead = _text(protagonist) or (names[0] if names else "")

    # ① 参考素材：每个角色一张人物参考图
    materials: list[Material] = []
    for i, name in enumerate(names, start=1):
        materials.append(Material(
            index=i,
            kind="image",
            role="人物参考",
            description=f"锁定{name}的面部特征、发型与服装造型",
        ))

    # ② 核心创意
    action_text = _clamp(action or description or "", 120)
    scene_text = _clamp(scene_hint or "", 40)
    subject = lead or _PLACEHOLDER_LEAD
    loc = _extract_location(description or "", location) or scene_text

    # ③ 画面过程
    duration = float(duration) if duration and duration > 0 else 3.0
    # 台词过长时按句读压缩，避免打爆镜头时长校验
    dialogue_text = _fit_dialogue(dialogue, duration)

    shots = [
        Shot(
            start_sec=0.0,
            end_sec=duration,
            scale=normalize_scale(shot_type),
            camera=normalize_camera(movement),
            action=action_text,
            dialogue=dialogue_text,
            sound=_clamp(sound_effect or "", 40),
            no_bgm=no_bgm,
        )
    ]

    return AgnesPromptRequest(
        mode="multimodal" if materials else "text_only",
        duration_sec=duration,
        aspect_ratio=aspect_ratio,
        style=style,
        is_one_cut=is_one_cut,
        subject=subject,
        location=loc,
        event=action_text,
        materials=materials,
        shots=shots,
        no_bgm=no_bgm,
        no_readable_text=no_readable_text,
        no_extra_people=bool(len(names) <= 1),
    )


def _fit_dialogue(dialogue: str | None, duration: float) -> str:
    """按每秒 6 字上限裁剪台词，超长部分截断并加省略号。"""
    text = _text(dialogue)
    if not text:
        return ""
    limit = max(6, int(duration * 6))
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip("，,。.、") + "…"


def build_agnes_storyboard_prompt(
    *,
    shot_number: int,
    shot_type: str | None,
    movement: str | None,
    action: str | None,
    dialogue: str | None,
    description: str | None,
    duration: float,
    sound_effect: str | None = None,
    character_names: list[str] | None = None,
    protagonist: str | None = None,
    location: str | None = None,
    scene_hint: str | None = None,
    style: str = "写实电影质感",
    aspect_ratio: str = "9:16",
    is_one_cut: bool = False,
    no_bgm: bool = True,
    no_readable_text: bool = True,
    body_limit: int = DEFAULT_AGNES_BODY_LIMIT,
) -> str:
    """
    生成带 AGNES_PROMPT_V1 标记的三段式提示词。

    超长时按句读边界压缩核心创意与画面过程，保证三段式结构完整。
    """
    duration = float(duration) if duration and duration > 0 else 3.0
    action_text = _clamp(action or description or "", 120)
    names = [n for n in (character_names or []) if _text(n)]
    lead = _text(protagonist) or (names[0] if names else _PLACEHOLDER_LEAD)
    loc = _extract_location(description or "", location) or _clamp(scene_hint or "", 40)

    body = _compose_body(
        shot_type=shot_type, movement=movement, action_text=action_text,
        dialogue=dialogue, description=description, duration=duration,
        sound_effect=sound_effect, names=names, lead=lead, loc=loc,
        style=style, aspect_ratio=aspect_ratio, no_bgm=no_bgm,
        no_readable_text=no_readable_text,
    )

    # 预算内直接返回；超预算则压缩动作描述后重试
    if len(body) <= body_limit:
        return f"{AGNES_PROMPT_V1} {body}"

    shrunk = _compose_body(
        shot_type=shot_type, movement=movement,
        action_text=_clamp(action_text, 60),
        dialogue=dialogue, description=_clamp(description or "", 60),
        duration=duration, sound_effect=sound_effect, names=names, lead=lead,
        loc=_clamp(loc, 20), style=style, aspect_ratio=aspect_ratio,
        no_bgm=no_bgm, no_readable_text=no_readable_text,
    )
    if len(shrunk) <= body_limit:
        return f"{AGNES_PROMPT_V1} {shrunk}"

    # 仍超预算：硬截断到句读边界 + 省略号
    return f"{AGNES_PROMPT_V1} {_clamp(shrunk, body_limit - 1)}…"


def _compose_body(
    *,
    shot_type: str | None,
    movement: str | None,
    action_text: str,
    dialogue: str | None,
    description: str | None,
    duration: float,
    sound_effect: str | None,
    names: list[str],
    lead: str,
    loc: str,
    style: str,
    aspect_ratio: str,
    no_bgm: bool,
    no_readable_text: bool,
) -> str:
    """拼装三段式本体（不含 AGNES_PROMPT_V1 标记）。"""
    sections: list[str] = []

    # ① 参考素材说明
    if names:
        mat_lines = ["【参考素材说明】"]
        for i, name in enumerate(names, start=1):
            mat_lines.append(f"@图片{i} 作为{name}的人物参考，锁定面部特征、发型与服装造型。")
        sections.append("\n".join(mat_lines))

    # ② 核心创意
    ratio = _ASPECT_LABEL.get(aspect_ratio, aspect_ratio)
    dur_label = f"{int(duration)}" if float(duration).is_integer() else f"{duration:g}"
    creative_parts = [f"{dur_label}秒，{ratio}"]

    # 主体：仅在有真实角色名时写出。「主角」是占位符，写了反而空洞
    # （此时动作描述里已经带了主体）。
    named_lead = lead and lead != _PLACEHOLDER_LEAD
    if named_lead:
        creative_parts.append(f"主体为{lead}")

    # 地点：若事件描述开头已含地点，别重复报一次
    event_text = action_text
    if loc:
        idx = event_text.find(loc)
        if 0 <= idx <= 8:
            event_text = event_text[idx + len(loc):].lstrip("，,。；;、 ")
        creative_parts.append(f"地点在{loc}")

    if event_text:
        creative_parts.append(event_text)

    sentence = "，".join(creative_parts) + "。"
    if style:
        sentence += f" {style}。"
    sections.append(f"【核心创意】\n{sentence}")

    # ③ 画面过程
    scale = normalize_scale(shot_type)
    camera = normalize_camera(movement)
    shot_line = f"0–{dur_label} 秒：{scale}，运镜{camera}"
    if action_text:
        shot_line += f"，{action_text}"
    if dialogue and _text(dialogue):
        shot_line += f"，台词：「{_fit_dialogue(dialogue, duration)}」"
    if sound_effect and _text(sound_effect):
        shot_line += f"，{_clamp(sound_effect, 40)}"
    if no_bgm:
        shot_line += "，无背景音乐"
    sections.append(f"【画面过程描述】\n{shot_line}。")
    if no_bgm:
        sections.append("不要额外添加背景音乐。")
    if no_readable_text:
        sections.append("不要生成可读文字、Logo 或水印。")
    if len(names) <= 1:
        sections.append("不要出现画面外的人物、背景演员或路人。")

    return "\n\n".join(sections).strip()


def is_agnes_prompt(text: str | None) -> bool:
    """判断提示词是否已是 Agnes 三段式格式。"""
    return (text or "").lstrip().startswith(AGNES_PROMPT_V1)


__all__ = [
    "AGNES_PROMPT_V1",
    "DEFAULT_AGNES_BODY_LIMIT",
    "build_agnes_storyboard_prompt",
    "is_agnes_prompt",
    "normalize_camera",
    "normalize_scale",
    "storyboard_to_agnes_request",
]
