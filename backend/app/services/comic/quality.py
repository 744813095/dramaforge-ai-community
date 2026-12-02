"""漫剧内容质量：角色一致、场景连续、拆镜增强、出图 prompt 与参考图链。"""

from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ...models.character import Character, Scene
from ...models.project import Episode, Project
from ...services.bible.scenes import resolve_scene_card, scene_prompt_from_card
from ...services.bible.series import bible_prompt_block, get_series_bible
from ...services.continuity import (
    build_character_consistency_prompt,
    build_scene_prompt,
    enforce_storyboard_scene_continuity,
)
from ..media.constants import HEAD_PAD
from .motion import movement_to_motion
from .prompt import build_comic_image_prompt
from .props import plan_shot_props
from .prompt_compiler import (
    build_comic_video_prompt,
    compile_comic_shot,
    validate_compiled_comic_shot,
)
from .timing import duration_for_shot, normalize_beat

_SHOT_TYPE_HINT = {
    "远景": "wide establishing shot, full environment visible",
    "全景": "full body shot, character and surroundings",
    "中景": "medium shot, waist up, clear facial expression",
    "近景": "close shot, chest up, emotional focus on face",
    "特写": "extreme close-up on face or key prop, shallow depth",
}

_SCENE_FALLBACK = "同一连续场景"

_COMPILED_COMPOSITION_SUFFIX = re.compile(
    r"^(?P<action>.+)。(?:"
    r"主次双人近景：.+占据前景主体并承担当前动作；.+位于侧面或后景，"
    r"两张脸都清晰、完整、可辨认；禁止全身远景，禁止复制任何角色。?|"
    r"双人全景：两人站位、视线和动作关系清楚，两张脸都清晰可辨；每个角色只出现一次。?|"
    r"面对面或过肩双人中景：两人上半身清楚，两张脸都清晰可辨；每个角色只出现一次。?|"
    r"(?:三人|四人|多人)群像(?:近景|中景|全景)：画面明确包含.+；所有角色的脸都清晰、完整、可辨认，"
    r"站位、视线和动作关系清楚；每个角色只出现一次，禁止遗漏、复制、镜像分身或额外头部。?|"
    r"单人(?:远景|全景|中景|近景|特写)：画面中只出现一个.+，禁止同一角色分身、镜像或额外头部。?"
    r")$"
)


def _strip_compiled_composition_suffix(value: str) -> str:
    text = " ".join((value or "").split()).strip()
    match = _COMPILED_COMPOSITION_SUFFIX.fullmatch(text)
    return match.group("action").rstrip(" ，。；;") if match else text


def comic_shot_type_hint(shot_type: Optional[str]) -> str:
    return _SHOT_TYPE_HINT.get((shot_type or "").strip(), _SHOT_TYPE_HINT["中景"])


def character_visual_note(char: Character) -> str:
    parts = [char.name]
    if char.age:
        parts.append(str(char.age))
    if char.appearance:
        parts.append((char.appearance or "")[:220])
    elif char.role_description:
        parts.append((char.role_description or "")[:120])
    return "，".join(p for p in parts if p)


def enrich_raw_comic_shots(
    raw_shots: list[dict],
    *,
    characters: list[Character],
    anchor_character: str = "",
    max_scene_transitions: int = 3,
    landscape_drama: bool = False,
) -> list[dict]:
    """为 LLM 原始分镜补 characters/scene，并做场景连续性硬约束。"""
    if not raw_shots:
        return []

    name_set = {c.name for c in characters}
    anchor = (anchor_character or "").strip()
    if not anchor:
        anchor = next((c.name for c in characters if c.role_type == "protagonist"), "")
    if not anchor and characters:
        anchor = characters[0].name

    if landscape_drama:
        anchor = ""

    enriched: list[dict] = []
    for item in raw_shots:
        if not isinstance(item, dict):
            continue
        shot = dict(item)
        desc = (shot.get("description") or shot.get("action") or "").strip()
        if not desc:
            continue
        shot.setdefault("description", desc)
        shot.setdefault("movement", shot.get("movement") or "固定")
        shot.setdefault("shot_type", shot.get("shot_type") or "中景")

        names = shot.get("characters")
        if not isinstance(names, list):
            names = []
        names = [str(n).strip() for n in names if str(n).strip() and (str(n).strip() in name_set or (landscape_drama and not name_set))]
        if anchor and anchor not in names:
            names.insert(0, anchor)
        if not names and anchor:
            names = [anchor]
        shot["characters"] = names[:4]
        if not shot.get("scene"):
            shot["scene"] = enriched[-1]["scene"] if landscape_drama and enriched else _SCENE_FALLBACK
        enriched.append(shot)

    if landscape_drama:
        # A change of camera or a spoken memory does not move the actors to a new set.
        # The director's per-shot pose and action carry wardrobe, handoff and eyeline continuity.
        return enriched
    return enforce_storyboard_scene_continuity(
        enriched,
        max_scene_transitions=max_scene_transitions,
        anchor_character=anchor,
        inject_live_prompts=False,
    )


def build_shot_image_prompt(
    shot_data: dict,
    *,
    prev_shot_data: Optional[dict],
    characters: list[Character],
    style: str = "manga",
    bible: Optional[dict] = None,
    scene_card: Optional[Scene] = None,
    landscape_drama: bool = False,
) -> str:
    """单镜漫画出图 prompt：画风 + 景别 + 角色一致 + 场景 + 前后镜衔接。"""
    char_by_name = {c.name: c for c in characters}
    sb_names = shot_data.get("characters") or []
    if isinstance(sb_names, str):
        sb_names = [sb_names]
    notes = [character_visual_note(char_by_name[n]) for n in sb_names if n in char_by_name]
    character_prompt = build_character_consistency_prompt(notes)

    scene_name = (shot_data.get("scene") or "").strip()
    scene_prompt = scene_prompt_from_card(scene_card, scene_name)
    if not scene_prompt and scene_name:
        scene_prompt = build_scene_prompt(scene_name)

    prev_end = ""
    if prev_shot_data:
        prev_end = (
            prev_shot_data.get("end_state")
            or prev_shot_data.get("description")
            or prev_shot_data.get("action")
            or ""
        )
        prev_end = str(prev_end)[:200]

    base_desc = (
        shot_data.get("description")
        or shot_data.get("action")
        or ""
    ).strip()
    shot_type = (shot_data.get("shot_type") or "中景").strip()
    st_hint = comic_shot_type_hint(shot_type)

    orientation = "横屏 16:9" if landscape_drama else "竖屏 9:16"
    if style == "live":
        continuity_line = "同一部真人短剧连续镜头，同一演员出演，脸型发型服装必须与系列设定一致，禁止换脸换衣。"
        frame_line = f"{orientation} 真人实拍电影剧照，真实光影，不要漫画感，不要水印，不要可读文字标题。"
    else:
        continuity_line = "同一部漫剧连续分镜，角色脸型发型服装必须与系列设定一致，禁止换脸换衣。"
        frame_line = f"{orientation} 单格漫画画面，不要分格边框，不要水印，不要可读文字标题。"
    parts = [
        build_comic_image_prompt(base_desc, style=style, landscape=landscape_drama),
        f"镜头景别：{shot_type}，{st_hint}。",
        "每个指定角色只出现一次，禁止重复人物、镜像分身、额外头部或肢体。",
        continuity_line,
        frame_line,
    ]
    if scene_prompt:
        parts.append(scene_prompt)
    if character_prompt:
        parts.append(character_prompt)
    bible_block = bible_prompt_block(bible or {}, sb_names)
    if bible_block:
        parts.append(bible_block)
    if prev_end:
        parts.append(f"承接上一格画面结尾：{prev_end}。")
    start = shot_data.get("start_state") or shot_data.get("continuity_anchor")
    if start:
        parts.append(f"本格开场状态：{str(start)[:240]}。")

    text = " ".join(p for p in parts if p)
    return re.sub(r"\s+", " ", text).strip()[:2400]


def shots_from_enriched_breakdown(
    raw_shots: list[dict],
    *,
    characters: list[Character],
    style: str = "manga",
    anchor_character: str = "",
    project: Optional[Project] = None,
    scene_cards: Optional[list[Scene]] = None,
    max_scene_transitions: int = 3,
    landscape_drama: bool = False,
) -> list[dict]:
    """连续性增强后的漫剧 shots（含 image_prompt / motion / duration）。"""
    bible = get_series_bible(project)
    anchor = anchor_character or (bible.get("protagonist_lock") or "")
    cards = scene_cards or []
    if landscape_drama:
        raw_shots, _ = plan_shot_props(raw_shots)

    enriched = enrich_raw_comic_shots(
        raw_shots,
        characters=characters,
        anchor_character=anchor,
        landscape_drama=landscape_drama,
        max_scene_transitions=max_scene_transitions,
    )
    shots: list[dict] = []
    prev: Optional[dict] = None
    for idx, r in enumerate(enriched):
        r = dict(r)
        for key in ("description", "story_action"):
            r[key] = _strip_compiled_composition_suffix(r.get(key) or "")
        compiled = compile_comic_shot(r, anchor_character=anchor, style_family=style)
        validation = validate_compiled_comic_shot(compiled, style)
        if validation:
            raise ValueError(f"镜头 {idx + 1} 提示词编译失败: {'; '.join(validation)}")

        shot_type = compiled.get("shot_type") or "中景"
        beat = normalize_beat(compiled.get("beat"), shot_index=idx)
        # v2：把 beat 也传给 movement_to_motion，未来可按 beat 反推方向
        motion = movement_to_motion(compiled.get("movement"), shot_type, beat=beat)
        if landscape_drama:
            if r.get("props"):
                motion["props"] = r["props"]
            seconds = r.get("edit_seconds")
            if type(seconds) in (int, float) and 0.8 <= seconds <= 5:
                motion["edit_seconds"] = float(seconds)
            if r.get("frame_subject") in {"人脸", "双人", "手部", "道具", "环境"}:
                motion["frame_subject"] = r["frame_subject"]
            for field in ("first_frame_pose", "performance_direction"):
                if isinstance(r.get(field), str) and r[field].strip():
                    motion[field] = r[field].strip()
        if r.get("voice_id") in {"Casual_Guy", "Friendly_Person"}:
            motion["voice_id"] = r["voice_id"]
        dialogue = compiled.get("dialogue") or ""
        cut_at = r.get("dialogue_cut_at")
        if (landscape_drama and dialogue.strip() and idx + 1 < len(enriched)
                and not (enriched[idx + 1].get("dialogue") or "").strip()
                and type(cut_at) in (int, float) and HEAD_PAD < cut_at <= 10):
            motion["dialogue_cut_at"] = cut_at
        scene_name = compiled.get("scene") or ""
        card = resolve_scene_card(scene_name, cards) if cards else None
        if beat:
            motion = {**motion, "beat": beat}
        from .. import prompt_compiler as prompt_facade

        compiled_prompts = prompt_facade.compile_comic_shot_prompts(
            compiled,
            prev_shot=prev,
            characters=characters,
            style=style,
            landscape_drama=landscape_drama,
            bible=bible,
            scene_card=card,
        )
        image_prompt = compiled_prompts.image_prompt
        compiled["image_prompt"] = image_prompt
        video_prompt = compiled_prompts.video_prompt
        compiled["video_prompt"] = video_prompt
        validation = validate_compiled_comic_shot(compiled, style)
        if validation:
            raise ValueError(f"镜头 {idx + 1} 提示词编译失败: {'; '.join(validation)}")
        shots.append({
            "description": r["description"] if landscape_drama else compiled.get("description") or "",
            "story_action": compiled.get("story_action") or "",
            "focus_actor": compiled.get("focus_actor") or "",
            "composition": compiled.get("composition") or "",
            "shot_type": shot_type,
            "movement": compiled.get("movement") or "固定",
            "dialogue": dialogue,
            "scene": scene_name,
            "scene_id": card.id if card else None,
            "characters": compiled.get("characters") or [],
            "beat": beat,
            "emotion": compiled.get("emotion"),
            "image_prompt": image_prompt,
            "video_prompt": video_prompt,
            "motion": motion,
            "duration": duration_for_shot(
                dialogue, beat, shot_type=shot_type, shot_index=idx
            ),
            "start_state": compiled.get("start_state"),
            "end_state": compiled.get("end_state"),
        })
        if landscape_drama:
            from .images import visible_frame_cast
            motion["frame_cast"] = visible_frame_cast(r, compiled)
        prev = compiled
    return shots


async def load_episode_characters(db: AsyncSession, episode_id: int) -> tuple[Episode, list[Character]]:
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")
    stmt = (
        select(Character)
        .where(Character.project_id == ep.project_id)
        .order_by(Character.sort_order)
    )
    result = await db.execute(stmt)
    return ep, list(result.scalars().all())


def resolve_comic_style(project: Optional[Project]) -> str:
    """从项目扩展或题材推断漫画画风。"""
    if not project:
        return "manga"
    genre = (project.genre or "").strip()
    if any(k in genre for k in ("古风", "仙侠", "武侠", "宫斗")):
        return "manhua"
    if any(k in genre for k in ("写实", "悬疑", "都市")):
        return "manhua"
    return "manga"


def reference_urls_for_shot(
    shot_char_names: list[str],
    characters: list[Character],
    prev_image_url: Optional[str],
) -> list[str]:
    """出图参考链：上一镜成片 > 角色立绘（主角优先）。"""
    urls: list[str] = []
    if prev_image_url and prev_image_url.strip():
        urls.append(prev_image_url.strip())

    char_by_name = {c.name: c for c in characters}
    ordered_names = list(shot_char_names)
    protagonists = [n for n in ordered_names if char_by_name.get(n) and char_by_name[n].role_type == "protagonist"]
    others = [n for n in ordered_names if n not in protagonists]
    for name in protagonists + others:
        c = char_by_name.get(name)
        if c and c.image_url:
            urls.append(c.image_url)
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        key = u.split("?", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(u)
    return out[:3]
