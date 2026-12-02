"""漫剧单集发布包（标题/简介/标签，本地兜底 + 可选 AI）。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ...models.project import Episode, Project

_BASIC_SENSITIVE = ("赌博", "色情", "毒品", "枪支", "自杀教程")


def fallback_comic_publish_pack(project: Project, episode: Episode) -> dict[str, Any]:
    title = project.title or "漫剧"
    ep_title = episode.title or f"第{episode.episode_number}集"
    hook = (episode.summary or episode.outline or "")[:80] or "开局即高能，竖屏动态漫日更"
    genre = project.genre or "都市情感"
    # 集名常直接沿用剧名（如“剧名·新链路复验”），重复拼接会出现“X·X”
    dedup = ep_title == title or (title and title in ep_title)
    return {
        "recommended_title": ep_title if dedup else f"{title}·{ep_title}",
        "titles": [
            f"{title}：{ep_title}",
            f"{ep_title}｜{hook[:20]}",
            f"动态漫｜{title}",
        ],
        "short_description": hook,
        "description": f"{hook}。竖屏动态漫，分镜+配音+字幕，适合短视频平台连载。",
        "cover_copy": hook[:22] or "今晚更新",
        "cover_prompt": (
            f"竖屏 9:16 动态漫封面，{genre}题材，主角情绪特写，国漫质感，"
            "戏剧光影，无文字无水印，商业连载封面。"
        ),
        "hashtags": ["动态漫", "漫剧", genre, project.audience or "女频"],
        "selling_points": ["竖屏 9:16", "分镜连贯", "配音字幕", "日更友好"],
        "source": "local",
        "production_mode": "comic",
    }


def scan_publish_pack_sensitive(pack: dict) -> dict:
    """P7：发布文案敏感词扫描。"""
    text = " ".join(
        str(pack.get(k) or "")
        for k in ("recommended_title", "short_description", "description", "cover_copy")
    )
    if isinstance(pack.get("titles"), list):
        text += " " + " ".join(str(t) for t in pack["titles"])
    hits = [p for p in _BASIC_SENSITIVE if p in text]
    return {"hits": hits, "clean": not hits}


async def build_comic_publish_pack(
    db: AsyncSession,
    episode_id: int,
    *,
    use_ai: bool = False,
) -> dict[str, Any]:
    episode = await db.get(Episode, episode_id)
    if not episode:
        raise ValueError("集不存在")
    project = await db.get(Project, episode.project_id)
    if not project:
        raise ValueError("项目不存在")

    pack = fallback_comic_publish_pack(project, episode)
    pack["episode_id"] = episode_id
    pack["project_id"] = project.id

    if not use_ai:
        return pack

    try:
        from ...ai.manager import AIManager
        from ...ai.utils import clean_think_tags, extract_json

        mgr = AIManager(db)
        provider = await mgr.get_text_provider()
        script_snip = (episode.script_content or "")[:2000]
        prompt = f"""为这部竖屏漫剧单集生成发布 JSON（不要 markdown）：
剧名：{project.title}
题材：{project.genre}
第{episode.episode_number}集：{episode.title or ''}
梗概：{script_snip[:600]}

字段：recommended_title, titles(数组3条), short_description, description, cover_copy, cover_prompt, hashtags(数组), selling_points(数组)"""
        text = await provider.generate_text(
            messages=[{"role": "user", "content": prompt}],
            system="你是漫剧发行运营，只输出合法 JSON 对象。",
        )
        data = extract_json(clean_think_tags(text))
        if isinstance(data, dict):
            for key in pack:
                if key in data and data[key]:
                    pack[key] = data[key]
            pack["source"] = "ai"
    except Exception:
        pass

    return pack