"""Deterministic structured compiler for comic image/video prompts."""

from __future__ import annotations

import re

COMIC_PROMPT_V1 = "COMIC_PROMPT_V1"
NEAR_SHOTS = {"近景", "特写"}
WIDE_SHOTS = {"远景", "全景"}
STYLE_FAMILIES = {"manga", "manhua", "realistic", "live"}
STYLE_LOCKS = {
    "manga": "保持输入首帧的日式漫画风格、精细线稿、网点阴影、角色外观和构图。",
    "manhua": "保持输入首帧的国漫画风、角色线稿、赛璐璐上色、脸型、发型、服装和构图，禁止转成真人。",
    "realistic": "保持输入首帧的写实插画风格、厚涂质感、电影级打光、角色外观和构图，禁止转成真人。",
    "live": "保持输入首帧的真人演员、服装、光线和构图，保持真人实拍电影风格。",
}
STYLE_RETRY_LABELS = {
    "manga": "日式漫画风格",
    "manhua": "国漫画风",
    "realistic": "写实插画风格",
    "live": "真人实拍电影风格",
}

_RAIN_WEATHER = re.compile(
    r"暴雨|大雨|小雨|阵雨|雷雨|雨天|雨夜|雨中|雨幕|雨势|雨水|雨滴|下雨|淋雨|rain(?:y|fall)?",
    re.IGNORECASE,
)
_SNOW_WEATHER = re.compile(
    r"暴雪|大雪|小雪|阵雪|雪天|雪夜|雪中|雪花|下雪|积雪|snow(?:y|fall)?",
    re.IGNORECASE,
)


def _weather_family(shot: dict) -> tuple[str, str | None]:
    explicit = str(shot.get("weather") or "").strip()
    if explicit:
        source = explicit
    else:
        source = " ".join(
            str(shot.get(key) or "")
            for key in ("environment", "scene", "story_action")
        )
        for name in shot.get("characters") or []:
            source = source.replace(str(name), "")
        source = source.replace("雨伞", "").replace("rain umbrella", "")
    if _RAIN_WEATHER.search(source):
        return explicit or "雨天", "rain"
    if _SNOW_WEATHER.search(source):
        return explicit or "雪天", "snow"
    return explicit, None


def normalize_style_family(style: str | None) -> str:
    return style if style in STYLE_FAMILIES else "manga"


def style_family_from_versioned_prompt(prompt: str) -> str:
    marker = re.search(r"\bSTYLE_FAMILY:(manga|manhua|realistic|live)\b", prompt or "")
    if marker:
        return marker.group(1)
    text = prompt or ""
    if "真人演员" in text or "真人实拍" in text:
        return "live"
    if "写实插画" in text or "厚涂质感" in text:
        return "realistic"
    if "日式漫画" in text or "网点阴影" in text:
        return "manga"
    return "manhua"


def extract_story_action(description: str, character_names: list[str]) -> str:
    text = " ".join((description or "").split())
    for marker in ("画面内容：", "呈现：", "Frame content:"):
        if marker in text:
            text = text.rsplit(marker, 1)[-1].strip()
    text = re.sub(r"^(?:主角视觉锚点|双人同框镜头)[：:]", "", text).strip()
    ordered_names = sorted(set(character_names), key=lambda name: (-len(name), name))
    wrapper_names = "|".join(re.escape(name) for name in ordered_names if name)
    if wrapper_names:
        text = re.sub(rf"^(?:(?:{wrapper_names})始终[^；;]*[；;]\s*)+", "", text)
    for name in ordered_names:
        text = re.sub(rf"(?:{re.escape(name)}){{2,}}", name, text)
        text = text.replace(f"{name}同框看向", f"{name}看向")
    text = re.sub(r"(?:同框看向){2,}", "同框看向", text)
    text = re.sub(r"[；;]\s*(?:同一演员|同一服装).*$", "", text)
    return text.strip(" ，。；;")


def _focus_actor(action: str, characters: list[str], anchor: str) -> str:
    matches = [(action.find(name), name) for name in characters if name and name in action]
    matches = [item for item in matches if item[0] >= 0]
    if matches:
        return min(matches)[1]
    return characters[0] if characters else anchor


def compile_comic_shot(
    shot: dict,
    anchor_character: str,
    style_family: str | None = None,
) -> dict:
    compiled = dict(shot)
    # 丢弃上游遗留的短剧图/视频提示词，避免真人风格词混入校验与成稿。
    compiled.pop("image_prompt", None)
    compiled.pop("video_prompt", None)
    characters = list(dict.fromkeys(str(name).strip() for name in shot.get("characters") or [] if str(name).strip()))
    action = extract_story_action(shot.get("story_action") or shot.get("description") or shot.get("action") or "", characters)
    focus = _focus_actor(action, characters, anchor_character)
    shot_type = (shot.get("shot_type") or "中景").strip()
    is_multi = len(characters) >= 2
    if len(characters) >= 3:
        group_names = "、".join(characters)
        count_label = {3: "三人", 4: "四人"}.get(len(characters), "多人")
        if shot_type in NEAR_SHOTS:
            composition = "group_close_shot"
            frame_label = f"{count_label}群像近景"
        elif shot_type in WIDE_SHOTS:
            composition = "group_wide_shot"
            frame_label = f"{count_label}群像全景"
        else:
            composition = "group_medium_shot"
            frame_label = f"{count_label}群像中景"
        composition_text = (
            f"{frame_label}：画面明确包含{group_names}；所有角色的脸都清晰、完整、可辨认，"
            "站位、视线和动作关系清楚；每个角色只出现一次，禁止遗漏、复制、镜像分身或额外头部。"
        )
    elif is_multi and shot_type in NEAR_SHOTS:
        composition = "lead_support_close_two_shot"
        support = next(name for name in characters if name != focus)
        composition_text = (
            f"主次双人近景：{focus}占据前景主体并承担当前动作；"
            f"{support}位于侧面或后景，两张脸都清晰、完整、可辨认；禁止全身远景，禁止复制任何角色。"
        )
    elif is_multi and shot_type in WIDE_SHOTS:
        composition = "wide_two_shot"
        composition_text = "双人全景：两人站位、视线和动作关系清楚，两张脸都清晰可辨；每个角色只出现一次。"
    elif is_multi:
        composition = "medium_two_shot"
        composition_text = "面对面或过肩双人中景：两人上半身清楚，两张脸都清晰可辨；每个角色只出现一次。"
    else:
        composition = "single"
        composition_text = f"单人{shot_type}：画面中只出现一个{focus}，禁止同一角色分身、镜像或额外头部。"
    compiled.update({
        "story_action": action,
        "focus_actor": focus,
        "composition": composition,
        "characters": characters,
        "style_family": normalize_style_family(style_family or shot.get("style_family")),
        "description": f"{action}。{composition_text}",
    })
    return compiled


def build_comic_video_prompt(shot: dict, prev_shot: dict | None, style: str) -> str:
    action = shot["story_action"]
    composition = shot["description"].removeprefix(f"{action}。").strip()
    family = normalize_style_family(style)
    shot["style_family"] = family
    style_lock = STYLE_LOCKS[family]
    scene = str(shot.get("scene") or "当前场景")
    weather, weather_family = _weather_family(shot)
    continuity = f"连续性：保持{scene}的光线、道具位置和屏幕方向。"
    if weather:
        continuity += f" 天气状态保持为{weather}。"
    environment_motion = ""
    if weather_family == "rain":
        environment_motion = "、雨水运动"
    elif weather_family == "snow":
        environment_motion = "、雪花运动"
    motion = f"只做可控的细微动作：自然眨眼、呼吸和当前动作所需的局部运动{environment_motion}，镜头缓慢稳定移动。"
    negative = "禁止复制角色、额外头部或肢体、换脸、换衣、分格、海报、水印和可读大字。"
    return " ".join((COMIC_PROMPT_V1, f"STYLE_FAMILY:{family}", f"当前镜头动作：{action}。", composition, style_lock, continuity, motion, negative))[:1800]


def validate_compiled_comic_shot(shot: dict, style: str) -> list[str]:
    text = " ".join(str(shot.get(key) or "") for key in ("description", "image_prompt", "video_prompt"))
    issues = []
    for name in shot.get("characters") or []:
        if f"{name}{name}" in text:
            issues.append(f"角色名重复: {name}")
    if style != "live" and any(token in text.lower() for token in ("live-action", "office-drama", "真人实拍")):
        issues.append("漫剧提示词混入真人风格")
    if shot.get("composition") == "lead_support_close_two_shot" and "完整全身" in text:
        issues.append("主次双人近景与全身要求冲突")
    if not shot.get("story_action"):
        issues.append("当前镜头动作为空")
    return issues
