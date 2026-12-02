"""角色系列圣经：存于 Project.story_structure['series_bible']。"""

from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ...models.character import Character
from ...models.project import Project

_BIBLE_KEY = "series_bible"


def get_series_bible(project: Optional[Project]) -> dict:
    if not project or not project.story_structure:
        return {}
    raw = project.story_structure.get(_BIBLE_KEY)
    return raw if isinstance(raw, dict) else {}


def _wardrobe_hint(char: Character) -> str:
    text = (char.appearance or char.role_description or "")[:200]
    if not text:
        return "服装与全剧保持一致"
    for kw in ("穿", "西装", "裙", "制服", "衬衫", "外套", "T恤", "旗袍"):
        if kw in text:
            return text[:120]
    return text[:80] or "服装与全剧保持一致"


def _hair_hint(char: Character) -> str:
    text = (char.appearance or "")[:200]
    for kw in ("发", "短发", "长发", "马尾", "卷发"):
        if kw in text:
            m = re.search(r"[^，。；;]{0,20}(?:发|短发|长发|马尾)[^，。；;]{0,20}", text)
            if m:
                return m.group(0)[:60]
    return "发型与立绘一致"


def build_series_bible(
    project: Project,
    characters: list[Character],
) -> dict:
    """从项目 + 角色表生成圣经草案。"""
    protagonist = next((c for c in characters if c.role_type == "protagonist"), None)
    if not protagonist and characters:
        protagonist = characters[0]

    genre = (project.genre or "").strip()
    visual = "竖屏国漫写实风"
    if any(k in genre for k in ("古风", "仙侠", "武侠", "宫斗")):
        visual = "古风国漫，服饰朝代统一"
    elif any(k in genre for k in ("甜宠", "都市", "总裁")):
        visual = "现代都市国漫，办公室/家居光线自然"

    entries = []
    for c in characters[:12]:
        entries.append({
            "name": c.name,
            "role_type": c.role_type or "supporting",
            "wardrobe": _wardrobe_hint(c),
            "hair": _hair_hint(c),
            "tags": [c.role_type] if c.role_type else [],
            "locked": c.role_type == "protagonist",
        })

    return {
        "visual_style": visual,
        "tone": project.tone or "",
        "forbidden": ["换脸", "换装跳戏", "黑屏字幕卡", "可读标题水印"],
        "protagonist_lock": protagonist.name if protagonist else "",
        "characters": entries,
    }


def merge_bible_from_characters(
    project: Project,
    characters: list[Character],
    *,
    preserve_manual: bool = True,
) -> dict:
    existing = get_series_bible(project) if preserve_manual else {}
    fresh = build_series_bible(project, characters)
    if not existing:
        return fresh
    merged = dict(fresh)
    for key in ("visual_style", "forbidden", "protagonist_lock", "tone"):
        if existing.get(key):
            merged[key] = existing[key]
    by_name = {e["name"]: e for e in merged.get("characters") or []}
    for old in existing.get("characters") or []:
        if not isinstance(old, dict) or not old.get("name"):
            continue
        name = old["name"]
        if name in by_name and old.get("locked"):
            by_name[name] = {**by_name[name], **old}
    merged["characters"] = list(by_name.values())
    return merged


async def save_series_bible(db: AsyncSession, project: Project, bible: dict) -> dict:
    structure = dict(project.story_structure or {})
    structure[_BIBLE_KEY] = bible
    project.story_structure = structure
    await db.commit()
    await db.refresh(project)
    return bible


def bible_prompt_block(bible: dict, character_names: Optional[list[str]] = None) -> str:
    """注入出图 / 拆镜的文本块。"""
    if not bible:
        return ""
    parts: list[str] = []
    if bible.get("visual_style"):
        parts.append(f"全剧视觉风格：{bible['visual_style']}。")
    if bible.get("forbidden"):
        parts.append("禁止：" + "、".join(str(x) for x in bible["forbidden"][:6]) + "。")
    lock = bible.get("protagonist_lock") or ""
    chars = bible.get("characters") or []
    name_set = set(character_names or [])
    for entry in chars:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or ""
        if name_set and name not in name_set:
            continue
        seg = [name]
        if entry.get("hair"):
            seg.append(f"发型{entry['hair']}")
        if entry.get("wardrobe"):
            seg.append(f"服装{entry['wardrobe'][:80]}")
        if len(seg) > 1:
            parts.append("，".join(seg) + "。")
    if lock:
        parts.append(f"主角 {lock} 必须在关键镜保持同一可识别形象。")
    text = " ".join(parts)
    return re.sub(r"\s+", " ", text).strip()[:1200]