"""Continuity helpers for storyboard and video prompts."""

from __future__ import annotations

from typing import Any


CONTINUITY_MARKER = "This is one shot in a continuous filmed scene"
VISUAL_ANCHOR_MARKER = "Continuous visual anchor:"
FORBIDDEN_VISUAL_TOKENS = (
    "黑屏",
    "字幕卡",
    "白色字幕",
    "纯文字",
    "title card",
    "subtitle card",
    "black screen",
    "white text",
)
TIME_LOCATION_JUMP_TOKENS = (
    "白天",
    "夜晚",
    "深夜",
    "第二天",
    "次日",
    "傍晚",
    "清晨",
    "漆黑",
    "黑暗中",
    "回到",
    "茶水间",
    "通道",
    "走廊",
    "溜进",
    "潜入",
    "公寓",
    "家里",
    "酒店",
    "宴会厅",
    "电梯",
    "墙角",
    "廊柱",
    "办公区边缘",
    "拐角",
    "技术部",
    "另一端",
    "另一侧",
    "另一角",
    "快步走向",
    "前往",
    "退出",
    "离开",
    "离开办公室",
    "空荡的办公室",
    "空荡办公室",
)


def _text(value: Any, limit: int | None = None) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = "；".join(str(v) for v in value if v)
    text = str(value).strip()
    text = " ".join(text.split())
    if limit and len(text) > limit:
        return text[:limit].rstrip()
    return text


def _url_key(url: str) -> str:
    return (url or "").split("?", 1)[0].strip()


def is_character_reference_image(image_url: str | None, reference_urls: list[str]) -> bool:
    """Return True when an image URL is one of the static character reference portraits."""
    key = _url_key(image_url or "")
    if not key:
        return False
    return key in {_url_key(url) for url in reference_urls if url}


def flatten_reference_images(value: Any) -> list[str]:
    """Normalize DB-stored reference image payloads into a flat URL list."""
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if item]
    if isinstance(value, dict):
        urls: list[str] = []
        for item in value.values():
            urls.extend(flatten_reference_images(item))
        return urls
    return []


def build_character_consistency_prompt(character_notes: list[str]) -> str:
    notes = [_text(note, 260) for note in character_notes if _text(note)]
    if not notes:
        return ""
    return (
        "Character continuity: same actor identity, face, hairstyle, wardrobe and body type as previous shots. "
        + " | ".join(notes)
        + ". "
    )


def build_scene_prompt(location: str = "", time_of_day: str = "", description: str = "", atmosphere: str = "") -> str:
    parts = [_text(location), _text(time_of_day), _text(description, 220), _text(atmosphere, 160)]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    return "Scene continuity: " + ", ".join(parts) + ". "


def _storyboard_scene_name(shot: dict[str, Any], fallback: str = "公司办公区连续场面") -> str:
    scene = _text(shot.get("scene"), 80)
    return scene or fallback


def _storyboard_characters(shot: dict[str, Any]) -> str:
    characters = shot.get("characters")
    if isinstance(characters, list):
        names = [str(name).strip() for name in characters if str(name).strip()]
        return "、".join(names[:4])
    return _text(characters, 80)


def _storyboard_character_names(shot: dict[str, Any]) -> list[str]:
    characters = shot.get("characters")
    if isinstance(characters, list):
        return [str(name).strip() for name in characters if str(name).strip()]
    text = _text(characters, 120)
    if not text:
        return []
    return [name.strip() for name in text.replace("，", "、").split("、") if name.strip()]


def _dominant_storyboard_scene(storyboards: list[dict[str, Any]], fallback: str) -> str:
    counts: dict[str, int] = {}
    for item in storyboards:
        scene = _storyboard_scene_name(item, "")
        if scene:
            counts[scene] = counts.get(scene, 0) + 1
    if not counts:
        return fallback
    return sorted(counts.items(), key=lambda pair: (-pair[1], list(counts).index(pair[0])))[0][0]


def _has_forbidden_visual_text(*values: Any) -> bool:
    text = " ".join(_text(value).lower() for value in values if value)
    for safe_phrase in (
        "不要黑屏",
        "不用黑屏",
        "禁止黑屏",
        "不使用黑屏",
        "不是黑屏",
        "不用字幕卡",
        "不要字幕卡",
        "禁止字幕卡",
        "不使用字幕卡",
        "不用纯文字",
        "不要纯文字",
        "禁止纯文字",
        "no black screen",
        "no title card",
        "no subtitle card",
        "not a title card",
    ):
        text = text.replace(safe_phrase.lower(), "")
    return any(token.lower() in text for token in FORBIDDEN_VISUAL_TOKENS)


def _has_time_location_jump_text(*values: Any) -> bool:
    text = " ".join(_text(value) for value in values if value)
    for safe_phrase in ("没有离开", "不离开", "不能离开", "不要离开", "不得离开"):
        text = text.replace(safe_phrase, "")
    return any(token in text for token in TIME_LOCATION_JUMP_TOKENS)


def _has_visual_anchor_text(value: Any, anchor_character: str = "") -> bool:
    text = _text(value)
    anchor = _text(anchor_character)
    if not text:
        return False
    if (
        "主角视觉锚点" in text
        or "主角单人证据镜头" in text
        or "Protagonist-only reset frame" in text
        or "始终留在" in text
        or "始终在画面" in text
    ):
        return True
    return bool(anchor and anchor in text and ("同一桌" in text or "同一工位" in text or "同一会议桌" in text))


def _strip_time_location_jump_text(value: str) -> str:
    text = value or ""
    replacements = {
        "白天，": "",
        "白天": "",
        "夜晚，": "",
        "夜晚": "",
        "深夜，": "",
        "深夜": "",
        "第二天，": "",
        "第二天": "",
        "次日，": "",
        "次日": "",
        "傍晚，": "",
        "傍晚": "",
        "清晨，": "",
        "清晨": "",
        "漆黑的办公室": "同一办公区",
        "漆黑办公室": "同一办公区",
        "黑暗中": "同一办公区内",
        "回到自己工位": "仍在自己工位",
        "回到工位": "仍在工位",
        "茶水间的方向": "办公区玻璃隔断方向",
        "茶水间": "办公区一角",
        "茶水间监控": "办公区一角监控",
        "办公区通道": "办公区桌旁",
        "通道": "桌旁",
        "走廊": "办公桌旁",
        "溜进": "靠近",
        "潜入": "靠近桌面",
        "林小美公寓": "林小美的同一办公桌",
        "公寓": "同一办公桌",
        "家里": "同一办公桌",
        "星河酒店顶楼宴会厅": "电脑屏幕里的模糊会议安排",
        "酒店顶楼宴会厅": "电脑屏幕里的模糊会议安排",
        "酒店": "电脑屏幕里的模糊会议安排",
        "宴会厅": "电脑屏幕里的模糊会议安排",
        "电梯": "办公桌旁的玻璃隔断",
        "陈总监办公室": "同一办公区的玻璃隔断内侧",
        "总监办公室": "同一办公区的玻璃隔断内侧",
        "办公室门": "玻璃隔断旁",
        "推开": "靠近",
        "关上门": "把文件放回桌面",
        "反锁门": "把文件合上",
        "反锁": "合上文件",
        "锁上办公室门": "整理桌面文件",
        "门缝": "电脑屏幕反光",
        "（门外女声）": "（画面边缘女声）",
        "门外女声": "画面边缘女声",
        "门外": "同一办公桌旁",
        "门口": "桌边",
        "会议室大门": "桌边玻璃隔断",
        "大门": "玻璃隔断",
        "墙角阴影": "办公桌旁的阴影",
        "墙角": "办公桌旁",
        "廊柱": "桌边文件架",
        "办公区边缘拐角": "同一办公桌旁",
        "办公区边缘": "同一办公桌旁",
        "拐角": "桌旁",
        "技术部区域": "电脑聊天窗口",
        "技术部": "电脑聊天窗口",
        "会议室门口": "会议桌旁",
        "办公室另一侧": "电脑屏幕右侧",
        "办公室另一角": "桌面右角",
        "另一端": "桌面右端",
        "另一侧": "桌面右侧",
        "快步走向": "转身看向",
        "前往": "看向",
        "退出": "从画面边缘经过",
        "准备离开": "转身看向桌面",
        "离开办公室": "回到桌前",
        "离开": "转身",
        "镜头回到": "画面保持在",
        "由远及近": "在同一桌旁",
        "急促高跟鞋声": "桌旁脚步声",
        "高跟鞋声": "脚步声",
        "回到": "仍在",
        "空荡的办公室": "同一办公区",
        "空荡办公室": "同一办公区",
        "空无一人的办公室": "同一办公区",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)
    return text.strip(" ，。；;") or value


def _anchor_story_beat(text: str, *, anchor: str, scene_name: str) -> str:
    beat = _text(text, 520)
    if not beat:
        return f"{anchor}在{scene_name}同一桌边观察电脑、手机和文件，情绪随线索变化。"
    if "主角视觉锚点" in beat and "呈现：" in beat:
        beat = beat.rsplit("呈现：", 1)[-1].strip()

    beat = beat.replace("镜头给到", f"{anchor}在同一桌边看向")
    object_starts = ("电脑屏幕", "手机屏幕", "屏幕", "邮件", "文件", "照片", "倒计时")
    if beat.startswith(object_starts):
        return (
            f"{anchor}仍在{scene_name}的连续空间内，画面同时保留她的脸、手和现场关键道具；"
            f"她俯身看向电脑或手机，屏幕/文件内容作为她面前的道具出现：{beat}"
        )

    other_names = ("陈总监", "陈志明", "王丽", "顾明辰", "张副总", "张鹏", "前台小林", "周总", "刘经理")
    if any(beat.startswith(name) for name in other_names):
        return (
            f"{anchor}始终在{scene_name}前景或清晰侧身位置，眼神跟随现场人物的动作变化；"
            f"其他人物只在她身旁、对面、门口、屏幕反光或画面边缘入画：{beat}"
        )

    if anchor in beat:
        return (
            f"{anchor}始终在{scene_name}的同一连续空间内，脸、上半身、手、服装和关键道具保持连续；"
            f"{beat}"
        )

    return (
        f"{anchor}始终在{scene_name}前景或清晰侧身位置，通过表情、手机、电脑、文件或现场声响承接剧情；"
        f"现场发生的动作是：{beat}"
    )


def _coerce_shot_to_same_scene(
    shot: dict[str, Any],
    *,
    scene_name: str,
    prev_end: str,
    reason: str,
    inject_live_prompts: bool = True,
) -> None:
    """Rewrite one storyboard item so it stays in the previous filmed space."""
    characters = _storyboard_characters(shot) or "the same actors"
    action = _strip_time_location_jump_text(_text(shot.get("description") or shot.get("action") or shot.get("dialogue"), 420))
    if not action or _has_forbidden_visual_text(action):
        action = f"{characters}在{scene_name}内通过手机、电脑或文件看到关键线索，表情和动作发生明显变化"

    prev_phrase = f"承接上一镜头结尾：{prev_end}" if prev_end else "承接上一镜头结尾"
    shot["scene"] = scene_name
    shot["transition_from_prev"] = f"直切延续：{prev_phrase}，人物仍在{scene_name}，不换地点。"
    shot["start_state"] = f"{prev_phrase}；同一演员同一服装仍在{scene_name}，道具位置和光线保持一致。"
    if not _text(shot.get("end_state")):
        shot["end_state"] = f"{characters}在{scene_name}内完成动作后停在可接下一镜头的位置。"

    continuity_note = (
        f"连续性压缩：仍在{scene_name}内，围绕同一工位/同一张桌子，用手机、电脑、文件、屏幕反光或玻璃隔断呈现信息，"
        "画面始终锁在同一办公桌范围。"
    )
    original_desc = _text(shot.get("description"), 520)
    desc = _strip_time_location_jump_text(original_desc)
    must_replace = _has_forbidden_visual_text(desc) or _has_time_location_jump_text(desc)
    if not desc or must_replace:
        shot["description"] = f"{action}。{continuity_note}"
    elif "连续性压缩" not in desc:
        shot["description"] = f"{desc}（{continuity_note}）"
    elif desc != original_desc:
        shot["description"] = desc

    dialogue = _strip_time_location_jump_text(_text(shot.get("dialogue"), 360))
    if dialogue and not _has_time_location_jump_text(dialogue):
        shot["dialogue"] = dialogue
    elif dialogue:
        shot["dialogue"] = ""

    if not inject_live_prompts:
        # 漫剧路径会由 prompt_compiler 重新生成 image/video prompt；
        # 不可留下短剧 continuity 注入的 office-drama / live-action 文本。
        shot.pop("video_prompt", None)
        shot.pop("image_prompt", None)
    else:
        shot["video_prompt"] = _text(
            (
                f"In the same {scene_name}, {characters} continue from the previous shot without changing location. "
                f"Action: {shot['description']} "
                "Use only the same desk, chair, phone, computer, documents, monitor glow and glass partition to reveal story information. "
                "Keep identical actors, wardrobe, hairstyle, lighting, props and spatial layout. "
                "Stay entirely around one office workstation in continuous space and time."
            ),
            900,
        )
        shot["image_prompt"] = _text(
            (
                f"Exact first frame in the same {scene_name}, visually continuing from the previous shot. "
                f"{characters} remain in the same wardrobe and position continuity. "
                f"Show: {shot['description']} "
                "Realistic office-drama still frame with actors and props only."
            ),
            700,
        )

    anchor = _text(shot.get("continuity_anchor"), 360)
    hard_lock = f"同一演员、同一服装、同一场景布局、同一道具位置、同一光线和情绪；场景锁定：{scene_name}"
    if reason:
        hard_lock = f"{hard_lock}；已压缩原因：{reason}"
    shot["continuity_anchor"] = f"{anchor}；{hard_lock}" if anchor and hard_lock not in anchor else hard_lock
    if not _text(shot.get("prop_continuity")):
        shot["prop_continuity"] = "手机、电脑、文件、桌面物品位置连续"


def _apply_visual_anchor_to_shot(
    shot: dict[str, Any],
    *,
    scene_name: str,
    anchor_character: str,
    prev_end: str,
) -> None:
    """Keep every generated shot visually attached to one actor and one scripted location.

    AI video models drift when adjacent prompts switch between a person, a
    screen insert, a crowd reaction and another actor. The anchor pass rewrites
    each beat so the protagonist remains the visual center while story changes
    are shown as reactions, grounded interactions, documents, screens or doors.

    Multi-character shots (two_shot / group) get their own framing pass so that
    all on-screen actors remain visible and interact naturally instead of being
    pushed to the background.
    """
    anchor = _text(anchor_character, 40)
    if not anchor:
        return

    # Multi-character shots need both actors visible, not just the protagonist.
    if _is_multi_character_shot(shot):
        _apply_multi_character_anchor(
            shot,
            scene_name=scene_name,
            anchor_character=anchor,
            prev_end=prev_end,
        )
        return

    names = _storyboard_character_names(shot)
    if anchor not in names:
        names.insert(0, anchor)
    shot["characters"] = names[:4]
    shot["visual_anchor"] = anchor
    shot["anchor_character"] = anchor

    raw_desc = _strip_time_location_jump_text(
        _text(shot.get("story_action") or shot.get("description") or shot.get("action") or shot.get("dialogue"), 520)
    )
    shot["story_action"] = raw_desc
    desc = _anchor_story_beat(raw_desc, anchor=anchor, scene_name=scene_name)
    if not desc.startswith("主角视觉锚点"):
        desc = (
            f"主角视觉锚点：{anchor}始终留在{scene_name}前景或清晰侧身位置，脸、上半身、发型、服装和关键道具连续；"
            f"剧情信息通过她的反应、现场人物入画、电脑/手机/文件、屏幕反光或现场声响呈现：{desc}"
        )
    shot["description"] = _text(desc, 760)

    if prev_end:
        shot["start_state"] = (
            f"承接上一镜头结尾：{prev_end}；{anchor}仍在{scene_name}的同一连续空间内，"
            "同一姿态方向、同一服装发型、同一关键道具位置。"
        )
    elif not _text(shot.get("start_state")):
        shot["start_state"] = (
            f"开场建立：{anchor}位于{scene_name}，人物站位、手机、电脑、文件和门口/桌面等关键空间关系清楚。"
        )
    shot["end_state"] = (
        f"{anchor}仍停在{scene_name}，情绪和手中/现场关键道具状态可直接接下一镜头。"
    )

    anchor_note = (
        f"主角视觉锚点：{anchor}；同一演员、同一服装、同一发型、同一场景内关键道具、同一光线和同一屏幕方向；"
        "其他人物和信息必须围绕主角在当前剧情地点内呈现"
    )
    existing_anchor = _text(shot.get("continuity_anchor"), 360)
    shot["continuity_anchor"] = f"{existing_anchor}；{anchor_note}" if existing_anchor and anchor_note not in existing_anchor else anchor_note
    shot["prop_continuity"] = "同一场景内手机、电脑、文件、桌面/门口/玻璃隔断等关键道具位置连续；明确转场后重新建立新地点"


def enforce_storyboard_scene_continuity(
    storyboards: list[dict[str, Any]],
    *,
    max_scene_transitions: int = 2,
    anchor_character: str = "",
    inject_live_prompts: bool = True,
) -> list[dict[str, Any]]:
    """Apply a hard continuity pass before prompts are saved.

    The model is allowed to follow scripted locations, while generated videos
    still need stable actors, wardrobe, props and direct-cut logic. This pass
    keeps same-scene shots spatially locked and only permits a small number of
    explicit, story-required scene transitions.

    inject_live_prompts: 短剧路径写入 office-drama 图/视频提示词；漫剧应设为 False，
    由 comic prompt_compiler 另行编译，避免「真人风格」校验失败。
    """
    normalized = [dict(item) for item in storyboards if isinstance(item, dict)]
    if not normalized:
        return normalized

    fallback_scene = next((_storyboard_scene_name(item, "") for item in normalized if _storyboard_scene_name(item, "")), "")
    fallback_scene = fallback_scene or "公司办公区连续场面"
    current_scene = _dominant_storyboard_scene(normalized, fallback_scene)
    secondary_scene = ""
    scene_transitions = 0
    prev_end = ""

    for index, shot in enumerate(normalized):
        shot["shot_number"] = index + 1
        if not _text(shot.get("duration")):
            shot["duration"] = 3.0

        requested_scene = _storyboard_scene_name(shot, current_scene)
        transition_text = _text(shot.get("transition_from_prev"))
        wants_transition = bool(index > 0 and (requested_scene != current_scene or transition_text.startswith("转场")))
        forbidden = _has_forbidden_visual_text(
            shot.get("description"),
            shot.get("dialogue"),
            shot.get("video_prompt"),
            shot.get("image_prompt"),
        )
        time_jump = bool(index > 0 and _has_time_location_jump_text(shot.get("description"), shot.get("action")))
        if index > 0 and not time_jump:
            time_jump = _has_time_location_jump_text(shot.get("dialogue"))
        if wants_transition and transition_text.startswith("转场"):
            time_jump = False

        if index == 0:
            shot["scene"] = current_scene
            shot["transition_from_prev"] = "开场"
            if forbidden or requested_scene != current_scene:
                _coerce_shot_to_same_scene(
                    shot,
                    scene_name=current_scene,
                    prev_end=prev_end,
                    reason="统一单集主场景" if requested_scene != current_scene else "移除黑屏/字幕卡",
                    inject_live_prompts=inject_live_prompts,
                )
                shot["transition_from_prev"] = "开场"
                if _text(shot.get("start_state")).startswith("承接上一镜头"):
                    shot["start_state"] = f"开场建立：同一演员同一服装位于{current_scene}，道具位置和光线清楚。"
        elif wants_transition:
            is_known_scene = requested_scene == current_scene or requested_scene == secondary_scene
            can_open_second_scene = not secondary_scene and requested_scene != current_scene
            can_transition = (
                scene_transitions < max_scene_transitions
                and requested_scene != current_scene
                and (is_known_scene or can_open_second_scene)
                and not forbidden
                and not time_jump
            )
            if can_transition:
                scene_transitions += 1
                if not secondary_scene and requested_scene != normalized[0].get("scene"):
                    secondary_scene = requested_scene
                current_scene = requested_scene
                if not transition_text.startswith("转场"):
                    shot["transition_from_prev"] = f"转场：承接上一镜头结尾，进入{current_scene}，人物情绪和道具因果连续。"
                shot["scene"] = current_scene
            else:
                if forbidden:
                    reason = "移除黑屏/字幕卡"
                elif time_jump:
                    reason = "消除镜头时间跳跃"
                else:
                    reason = "超出单集允许的大场景跳转"
                _coerce_shot_to_same_scene(
                    shot,
                    scene_name=current_scene,
                    prev_end=prev_end,
                    reason=reason,
                    inject_live_prompts=inject_live_prompts,
                )
        else:
            shot["scene"] = current_scene
            if index > 0 and not transition_text.startswith("直切"):
                prev_phrase = f"上一镜头结尾：{prev_end}" if prev_end else "上一镜头结尾"
                shot["transition_from_prev"] = f"直切延续：承接{prev_phrase}，人物仍在{current_scene}，动作和情绪连续。"
            if forbidden or time_jump:
                reason = "消除直切镜头时间跳跃" if time_jump and not forbidden else "移除黑屏/字幕卡"
                _coerce_shot_to_same_scene(
                    shot,
                    scene_name=current_scene,
                    prev_end=prev_end,
                    reason=reason,
                    inject_live_prompts=inject_live_prompts,
                )

        anchor = _text(shot.get("continuity_anchor"), 360)
        hard_lock = f"同一演员、同一服装、同一场景布局、同一道具位置、同一光线和情绪；场景锁定：{shot.get('scene')}"
        if hard_lock not in anchor:
            shot["continuity_anchor"] = f"{anchor}；{hard_lock}" if anchor else hard_lock
        if not _text(shot.get("prop_continuity")):
            shot["prop_continuity"] = "手机、电脑、文件、桌面物品位置连续"

        _apply_visual_anchor_to_shot(
            shot,
            scene_name=current_scene,
            anchor_character=anchor_character,
            prev_end=prev_end,
        )

        prev_end = _text(shot.get("end_state") or shot.get("description") or shot.get("action"), 220)

    return normalized




def _is_multi_character_shot(shot: dict[str, Any]) -> bool:
    """Detect whether a shot involves multiple characters on screen."""
    composition = _text(shot.get("shot_composition"), 20).lower()
    if composition in ("two_shot", "group"):
        return True
    characters = shot.get("characters")
    if isinstance(characters, (list, tuple)) and len([c for c in characters if str(c).strip()]) >= 2:
        return True
    return False


def _cast_names(shot: dict[str, Any]) -> list[str]:
    characters = shot.get("characters")
    if isinstance(characters, (list, tuple)):
        return [str(c).strip() for c in characters if str(c).strip()]
    return []


def _exact_cast_lock_constraint(shot: dict[str, Any]) -> str:
    """Hard person-count lock for shots with a known bound cast.

    Video models tend to "act out" walking/movement beats by spawning a new
    look-alike actor instead of moving the existing one. Locking the exact
    on-screen head count from first to last frame prevents clone walk-ins.
    """
    names = _cast_names(shot)
    if not names:
        return ""
    count = len(names)
    word = "person" if count == 1 else "people"
    listed = "、".join(names[:4])
    return (
        f"STRICT CAST LOCK: exactly {count} {word} ({listed}) on screen from the first frame "
        "to the last frame. No additional person may enter the frame, walk in from off-screen, "
        "pass by in the background, or appear in mirrors, windows or glass reflections. "
        "Never duplicate or clone any listed character; each listed character appears exactly "
        "once at any moment. If the action requires movement, move the existing actor - "
        "do not introduce a new person."
    )


def _multi_character_composition_hint(shot: dict[str, Any]) -> str:
    """Build composition instruction for multi-character shots."""
    characters = shot.get("characters")
    if isinstance(characters, (list, tuple)):
        names = [str(c).strip() for c in characters if str(c).strip()]
    else:
        names = []
    if len(names) >= 2:
        char_desc = " and ".join(names[:3])
        return (
            f"This is a multi-character shot featuring {char_desc}. "
            "Frame all characters together in a two-shot or over-the-shoulder composition. "
            "Both characters must be visible and interacting naturally. "
            "Do not crop or hide any character outside the frame."
        )
    return (
        "This shot features multiple characters interacting. "
        "Frame all characters together in a two-shot or group composition. "
        "All characters must be visible and interacting naturally."
    )

def _apply_multi_character_anchor(
    shot: dict[str, Any],
    *,
    scene_name: str,
    anchor_character: str,
    prev_end: str,
) -> None:
    """Rewrite a multi-character shot so both/all actors appear together on screen.

    Unlike the single-person visual anchor, this keeps both the protagonist and
    the interaction partner clearly visible and physically close in frame.
    """
    anchor = _text(anchor_character, 40)
    names = _storyboard_character_names(shot)
    other_names = [n for n in names if n != anchor]
    all_names = ([anchor] if anchor else []) + other_names
    shot["characters"] = all_names[:4]
    shot["visual_anchor"] = anchor
    shot["anchor_character"] = anchor

    raw_desc = _strip_time_location_jump_text(
        _text(shot.get("story_action") or shot.get("description") or shot.get("action") or shot.get("dialogue"), 520)
    )
    if not raw_desc:
        other_label = "、".join(other_names[:2]) if other_names else "配角"
        raw_desc = f"{anchor}与{other_label}在{scene_name}内对话互动，情绪紧张，两人同时出现在画面中"
    shot["story_action"] = raw_desc

    desc = (
        f"双人同框镜头：{anchor}和{'、'.join(other_names[:2]) or '配角'}同时出现在画面中，"
        f"使用过肩镜头或面对面中景构图，两人都必须完整可见，不可裁切或模糊任何一方。"
        f"场景在{scene_name}内，保持同一演员、同一服装、同一场景布局。"
        f"画面内容：{raw_desc}"
    )
    shot["description"] = _text(desc, 760)

    if prev_end:
        shot["start_state"] = (
            f"承接上一镜头结尾：{prev_end}；{anchor}和{'、'.join(other_names[:2]) or '配角'}在{scene_name}的同一连续空间内，"
            "两人位置关系、服装发型和关键道具保持一致。"
        )
    elif not _text(shot.get("start_state")):
        shot["start_state"] = (
            f"开场建立：{anchor}和{'、'.join(other_names[:2]) or '配角'}在{scene_name}，两人站位、视线方向和关键空间关系清楚。"
        )
    shot["end_state"] = (
        f"{anchor}和{'、'.join(other_names[:2]) or '配角'}完成互动后停在可接下一镜头的位置，情绪和关系状态清楚。"
    )

    anchor_note = (
        f"双人同框镜头：{anchor}和{'、'.join(other_names[:2]) or '配角'}必须同时在画面中；"
        "使用过肩镜头、面对面中景或双人同框构图；同一演员、同一服装、同一发型、同一场景内关键道具、同一光线"
    )
    existing_anchor = _text(shot.get("continuity_anchor"), 360)
    shot["continuity_anchor"] = (
        f"{existing_anchor}；{anchor_note}" if existing_anchor and anchor_note not in existing_anchor else anchor_note
    )
    shot["prop_continuity"] = "同一场景内手机、电脑、文件、桌面/门口/玻璃隔断等关键道具位置连续；明确转场后重新建立新地点"


def build_continuity_video_prompt(
    shot: dict[str, Any],
    *,
    prev_shot: dict[str, Any] | None = None,
    scene_prompt: str = "",
    character_prompt: str = "",
) -> str:
    """Build a live-action prompt that treats the shot as part of a continuous scene."""
    raw_video_prompt = _text(shot.get("video_prompt"), 900)
    if CONTINUITY_MARKER in raw_video_prompt or VISUAL_ANCHOR_MARKER in raw_video_prompt:
        base_prompt = _text(shot.get("description") or shot.get("action"), 520)
    else:
        base_prompt = _text(raw_video_prompt or shot.get("description") or shot.get("action"), 700)
    description = _text(shot.get("description"), 260)
    start_state = _text(shot.get("start_state") or shot.get("transition_from_prev"), 260)
    end_state = _text(shot.get("end_state"), 220)
    continuity_anchor = _text(shot.get("continuity_anchor") or shot.get("scene_continuity"), 260)
    prop_continuity = _text(shot.get("prop_continuity"), 180)
    scene_name = _text(shot.get("scene"), 120)
    visual_anchor = _text(shot.get("visual_anchor") or shot.get("anchor_character"), 80)

    is_multi = _is_multi_character_shot(shot)
    parts = [
        "Live-action vertical 9:16 Chinese short drama footage, realistic acting, natural lighting.",
        "This is one shot in a continuous filmed scene, not a standalone clip.",
        "Scripted-location continuity rule: inside the current scripted location, keep the same local layout, props, lighting and screen direction; when an explicit scene transition is stated, clearly establish the new scripted location.",
    ]
    if is_multi:
        parts.append("All actors remain visible and recognizable; do not swap face, age, hairstyle, wardrobe or body type.")
        parts.append(_multi_character_composition_hint(shot))
    else:
        parts.append("The principal actor remains visible and recognizable as the same person; do not swap face, age, hairstyle, wardrobe or body type.")
        parts.append(f"{VISUAL_ANCHOR_MARKER} keep the protagonist visible in the foreground or clear three-quarter view in every shot within the current scripted location.")
        if visual_anchor:
            parts.append(f"The visual anchor actor is {visual_anchor}; frame all secondary people, screens and props in relation to {visual_anchor}.")
    cast_lock = _exact_cast_lock_constraint(shot)
    if cast_lock:
        parts.append(cast_lock)
    if prev_shot:
        prev_end = _text(prev_shot.get("end_state") or prev_shot.get("description") or prev_shot.get("action"), 260)
        prev_scene = _text(prev_shot.get("scene"), 120)
        scene_changed = bool(scene_name and prev_scene and scene_name != prev_scene)
        if scene_changed:
            parts.append(
                f"Scene transition continuity: the previous shot was in {prev_scene}; this shot begins in {scene_name}. "
                "Carry the same story moment and emotional pressure into the new location, and clearly establish the new space."
            )
            if prev_end:
                parts.append(f"The previous shot ends with {prev_end}.")
        elif prev_end:
            parts.append(f"Direct cut continuity: the previous shot ends with {prev_end}.")
        if start_state:
            parts.append(f"This shot must start from that exact state: {start_state}.")
        else:
            parts.append("This shot must begin exactly where the previous shot ended, unless this is an explicit scene transition.")
        if not scene_changed:
            parts.append("Keep the exact same local geography and prop positions as the previous shot.")
    else:
        parts.append("Opening continuity: establish the exact location, actor positions, wardrobe, props and emotional state.")
    if end_state:
        parts.append(f"End state for the next shot: {end_state}.")

    if scene_prompt:
        parts.append(scene_prompt)
    if character_prompt:
        parts.append(character_prompt)
    if continuity_anchor:
        parts.append(f"Continuity anchor: {continuity_anchor}.")
    if prop_continuity:
        parts.append(f"Prop continuity: {prop_continuity}.")
    # Shot action must precede the generic boilerplate: the prompt is truncated
    # to a hard length limit downstream, and losing the action beat is far more
    # damaging than losing style/prop reminders.
    if description:
        # 表情自然约束，避免 AI 生成时脸部过度夸张变形
        parts.append(
            "Facial expressions must stay natural and restrained - no exaggerated grimaces, "
            "wide-open mouths, distorted features or cartoonish reactions. "
            "Keep faces recognizably human with realistic micro-expressions."
        )
        parts.append(f"Shot action: {description}.")
    parts.extend([
        "Keep the same actors, wardrobe, hairstyle, props, screen direction, spatial layout, lighting and emotional state across adjacent shots.",
        "Keep every story beat filmable using live actors and concrete in-scene props such as a meeting table, office desk, computer, phone, files, door handle, hands, faces and glass partition.",
        "Use over-shoulder framing, two-shot, screen reflection, door or entry sound, and protagonist reaction instead of isolated inserts.",
    ])

    parts.extend([
        "Avoid unrelated background people, poster look, montage or fantasy style.",
        "All story information must appear through live actors, props and in-scene actions inside the scripted location.",
    ])
    if base_prompt:
        parts.append(base_prompt)
    return _text(" ".join(parts), 1800)


def build_continuity_image_prompt(
    shot: dict[str, Any],
    *,
    prev_shot: dict[str, Any] | None = None,
    scene_prompt: str = "",
    character_prompt: str = "",
) -> str:
    """Build an opening-frame image prompt for image-to-video continuity."""
    description = _text(
        shot.get("image_prompt")
        or shot.get("description")
        or shot.get("video_prompt")
        or shot.get("action"),
        700,
    )
    start_state = _text(shot.get("start_state") or shot.get("transition_from_prev"), 240)
    continuity_anchor = _text(shot.get("continuity_anchor") or shot.get("scene_continuity"), 240)
    scene_name = _text(shot.get("scene"), 120)
    visual_anchor = _text(shot.get("visual_anchor") or shot.get("anchor_character"), 80)
    prev_end = ""
    if prev_shot:
        prev_end = _text(prev_shot.get("end_state") or prev_shot.get("description") or prev_shot.get("action"), 220)
        prev_scene = _text(prev_shot.get("scene"), 120)
        if scene_name and prev_scene and scene_name != prev_scene:
            prev_end = f"scene transition from {prev_scene} after {prev_end} into {scene_name}"

    is_multi = _is_multi_character_shot(shot)
    parts = [
        "Vertical 9:16 realistic live-action still frame for a Chinese short drama.",
        "This image is the exact first frame of the shot, not a character portrait and not a poster.",
        "Location continuity: keep the current scripted location's layout, props, lighting and screen direction; if this is an explicit scene transition, establish the new scripted location clearly.",
    ]
    if is_multi:
        parts.append("All actors must be the same recognizable persons with the same hairstyle, wardrobe, age and body type.")
        parts.append(_multi_character_composition_hint(shot))
    else:
        parts.append("The principal actor must be the same recognizable person with the same hairstyle, wardrobe, age and body type.")
        parts.append(f"{VISUAL_ANCHOR_MARKER} the protagonist stays visible in frame within the current scripted location.")
        if visual_anchor:
            parts.append(f"The visual anchor actor is {visual_anchor}; compose the frame around {visual_anchor}.")
    cast_lock = _exact_cast_lock_constraint(shot)
    if cast_lock:
        parts.append(cast_lock)
    if prev_end:
        parts.append(f"It visually continues after the previous shot ended with {prev_end}.")
    if start_state:
        parts.append(f"Opening state: {start_state}.")
    if scene_prompt:
        parts.append(scene_prompt)
    if character_prompt:
        parts.append(character_prompt)
    if continuity_anchor:
        parts.append(f"Continuity anchor: {continuity_anchor}.")
    if description:
        parts.append(f"Frame content: {description}.")
    parts.append("Real office-drama photography, natural performance, consistent wardrobe and props, composed like adjacent shots from a real filmed scene.")
    return _text(" ".join(parts), 1500)


def _ratio(count: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(count / total, 3)


def _shot_value(shot: Any, name: str) -> Any:
    if isinstance(shot, dict):
        return shot.get(name)
    return getattr(shot, name, None)


def _shot_number(shot: Any, fallback: int) -> int:
    value = _shot_value(shot, "shot_number")
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def analyze_episode_continuity(storyboards: list[Any]) -> dict[str, Any]:
    """Heuristic continuity audit for generated storyboards.

    This does not pretend to be computer vision. It checks whether the pipeline
    produced the continuity scaffolding needed for adjacent AI video shots to
    behave like one filmed scene instead of unrelated clips.
    """
    total = len(storyboards)
    if total == 0:
        return {
            "score": 0,
            "grade": "D",
            "needs_repair": True,
            "issues": ["该集没有分镜，无法判断镜头连续性"],
            "warnings": [],
            "passed": [],
            "stats": {
                "total": 0,
                "prompt_coverage": 0,
                "transition_coverage": 0,
                "state_coverage": 0,
                "actor_lock_coverage": 0,
                "visual_anchor_coverage": 0,
                "first_frame_coverage": 0,
                "scene_transition_count": 0,
                "max_scene_transitions": 0,
                "forbidden_visual_count": 0,
                "direct_time_jump_count": 0,
            },
        }

    marker_count = 0
    transition_count = 0
    state_count = 0
    actor_lock_count = 0
    visual_anchor_count = 0
    first_frame_count = 0
    scene_transition_count = 0
    forbidden_visual_count = 0
    direct_time_jump_count = 0
    weak_shots: list[int] = []
    missing_transition: list[int] = []
    missing_state: list[int] = []
    forbidden_visual_shots: list[int] = []
    direct_time_jump_shots: list[int] = []

    for index, shot in enumerate(storyboards, start=1):
        shot_no = _shot_number(shot, index)
        prompt = _text(_shot_value(shot, "video_prompt"))
        image_prompt = _text(_shot_value(shot, "image_prompt"))
        description = _text(_shot_value(shot, "description"))
        dialogue = _text(_shot_value(shot, "dialogue"))

        has_marker = CONTINUITY_MARKER in prompt
        is_scene_transition = "Scene transition continuity:" in prompt
        has_transition = (
            "Opening continuity:" in prompt
            if index == 1
            else ("Direct cut continuity:" in prompt or is_scene_transition)
        )
        has_state = (
            ("End state for the next shot:" in prompt)
            and (index == 1 or "This shot must start" in prompt or "This shot must begin exactly" in prompt)
        )
        has_actor_lock = "same actors, wardrobe, hairstyle, props" in prompt or "Character continuity:" in prompt
        has_visual_anchor = VISUAL_ANCHOR_MARKER in prompt and (
            _has_visual_anchor_text(description) or "visual anchor actor" in prompt.lower()
        )
        first_frame_url = _text(_shot_value(shot, "first_frame_image"))
        has_first_frame = (
            "exact first frame" in image_prompt
            or "Opening state:" in image_prompt
            or "visually continues" in image_prompt
            or bool(first_frame_url)
            or (index > 1 and "Direct cut continuity:" in prompt)
        )

        if has_marker:
            marker_count += 1
        if is_scene_transition:
            scene_transition_count += 1
        if has_transition:
            transition_count += 1
        else:
            missing_transition.append(shot_no)
        if has_state:
            state_count += 1
        else:
            missing_state.append(shot_no)
        if has_actor_lock:
            actor_lock_count += 1
        if has_visual_anchor:
            visual_anchor_count += 1
        if has_first_frame:
            first_frame_count += 1
        if _has_forbidden_visual_text(description, dialogue, prompt, image_prompt):
            forbidden_visual_count += 1
            forbidden_visual_shots.append(shot_no)
        if index > 1 and not is_scene_transition and _has_time_location_jump_text(
            description,
            _shot_value(shot, "action"),
            dialogue,
        ):
            direct_time_jump_count += 1
            direct_time_jump_shots.append(shot_no)

        if not (has_marker and has_transition and has_actor_lock):
            weak_shots.append(shot_no)

    prompt_coverage = _ratio(marker_count, total)
    transition_coverage = _ratio(transition_count, total)
    state_coverage = _ratio(state_count, total)
    actor_lock_coverage = _ratio(actor_lock_count, total)
    visual_anchor_coverage = _ratio(visual_anchor_count, total)
    first_frame_coverage = _ratio(first_frame_count, total)
    max_scene_transitions = 2
    excessive_scene_transitions = max(0, scene_transition_count - max_scene_transitions)

    score = round(
        prompt_coverage * 32
        + transition_coverage * 24
        + state_coverage * 18
        + actor_lock_coverage * 12
        + visual_anchor_coverage * 10
        + first_frame_coverage * 10
    )
    if excessive_scene_transitions:
        score -= min(20, excessive_scene_transitions * 8)
    if forbidden_visual_count:
        score -= min(25, forbidden_visual_count * 10)
    if direct_time_jump_count:
        score -= min(35, direct_time_jump_count * 7)
    score = max(0, min(100, int(score)))

    issues: list[str] = []
    warnings: list[str] = []
    passed: list[str] = []
    if prompt_coverage < 0.9:
        issues.append(f"连续性提示覆盖不足：{marker_count}/{total} 个镜头具备连续拍摄结构")
    else:
        passed.append("镜头均带连续拍摄结构")

    if transition_coverage < 0.9:
        issues.append(f"镜头转场/直切衔接不足：镜头 {', '.join(map(str, missing_transition[:12]))}")
    else:
        passed.append("镜头直切/转场关系清楚")

    if state_coverage < 0.75:
        warnings.append(f"起止状态承接偏弱：镜头 {', '.join(map(str, missing_state[:12]))}")
    else:
        passed.append("镜头起止状态可追踪")

    if actor_lock_coverage < 0.9:
        issues.append("演员、服装、道具和空间锁定不足，容易生成成彼此无关的独立片段")
    else:
        passed.append("演员服装道具锁定充分")

    if visual_anchor_coverage < 0.9:
        issues.append("主角视觉锚点不足，镜头容易切成独立人物/物件/屏幕片段")
    else:
        passed.append("主角视觉锚点覆盖充分")

    if excessive_scene_transitions:
        issues.append(
            f"场景跳转过多：{scene_transition_count} 次，建议控制在 {max_scene_transitions} 次以内，避免每组镜头像独立短片"
        )
    else:
        passed.append("场景切换频率适合真人连续拍摄")

    if forbidden_visual_count:
        issues.append(f"出现黑屏/字幕卡/纯文字画面：镜头 {', '.join(map(str, forbidden_visual_shots[:12]))}，必须改成真人现场动作")

    if direct_time_jump_count:
        issues.append(
            f"直切镜头存在时间跳跃：镜头 {', '.join(map(str, direct_time_jump_shots[:12]))}，需要改成同一时间连续动作"
        )

    if first_frame_coverage < 0.7:
        warnings.append("首帧提示不足，视频生成时较难保持上一镜头画面衔接")
    else:
        passed.append("首帧提示支持画面衔接")

    if not issues and score >= 90:
        passed.append(f"真人拍摄连续性评分 {score}/100")
    elif score < 85:
        warnings.append(f"真人拍摄连续性评分 {score}/100，建议重制分镜和视频")

    if len(weak_shots) > 12:
        weak_label = f"{', '.join(map(str, weak_shots[:12]))}..."
    else:
        weak_label = ", ".join(map(str, weak_shots))

    return {
        "score": score,
        "grade": "S" if score >= 90 else "A" if score >= 80 else "B" if score >= 70 else "C" if score >= 60 else "D",
        "needs_repair": (
            score < 85
            or prompt_coverage < 0.9
            or transition_coverage < 0.9
            or visual_anchor_coverage < 0.9
            or excessive_scene_transitions > 0
            or forbidden_visual_count > 0
            or direct_time_jump_count > 0
        ),
        "weak_shots": weak_shots,
        "weak_shots_label": weak_label,
        "issues": issues,
        "warnings": warnings,
        "passed": passed,
        "stats": {
            "total": total,
            "prompt_coverage": prompt_coverage,
            "transition_coverage": transition_coverage,
            "state_coverage": state_coverage,
            "actor_lock_coverage": actor_lock_coverage,
            "visual_anchor_coverage": visual_anchor_coverage,
            "first_frame_coverage": first_frame_coverage,
            "scene_transition_count": scene_transition_count,
            "max_scene_transitions": max_scene_transitions,
            "forbidden_visual_count": forbidden_visual_count,
            "direct_time_jump_count": direct_time_jump_count,
        },
    }
