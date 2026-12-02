"""分镜管理 API"""

import json
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.storyboard import Storyboard
from ..models.project import Episode
from sqlalchemy import select
from ..models.character import Character, Scene
from ..ai.manager import AIManager
from ..ai.agents.storyboard_artist import StoryboardArtistAgent
from ..services.continuity import (
    build_character_consistency_prompt,
    build_continuity_image_prompt,
    build_continuity_video_prompt,
    build_scene_prompt,
)
from .video import serialize_video_failure

router = APIRouter(prefix="/api/storyboards", tags=["storyboards"])


class StoryboardGenerateRequest(BaseModel):
    episode_id: int


@router.get("")
async def list_storyboards_by_project(project_id: int, db: AsyncSession = Depends(get_db)):
    """获取项目的所有分镜（按 episode_number + shot_number 排序），字段名兼容前端。"""
    stmt = (
        select(Storyboard, Episode.episode_number)
        .join(Episode, Storyboard.episode_id == Episode.id)
        .where(Episode.project_id == project_id)
        .order_by(Episode.episode_number, Storyboard.shot_number)
    )
    result = await db.execute(stmt)
    rows = result.all()
    return [
        {
            "id": s.id,
            "shot_number": s.shot_number,
            "episode_number": ep_num,
            "title": s.title,
            "shot_type": s.shot_type,
            "prompt": s.image_prompt or "",
            "image_prompt": s.image_prompt,
            "image_url": s.first_frame_image,
            "first_frame_image": s.first_frame_image,
            "duration": s.duration,
            "status": s.status or "pending",
        }
        for s, ep_num in rows
    ]


@router.get("/episode/{episode_id}")
async def list_storyboards(episode_id: int, db: AsyncSession = Depends(get_db)):
    """获取某集的分镜列表"""
    stmt = select(Storyboard).where(
        Storyboard.episode_id == episode_id
    ).order_by(Storyboard.shot_number)
    result = await db.execute(stmt)
    storyboards = result.scalars().all()
    return [
        {
            "id": s.id,
            "shot_number": s.shot_number,
            "title": s.title,
            "shot_type": s.shot_type,
            "angle": s.angle,
            "movement": s.movement,
            "action": s.action,
            "dialogue": s.dialogue,
            "description": s.description,
            "duration": s.duration,
            "image_prompt": s.image_prompt,
            "video_prompt": s.video_prompt,
            "first_frame_image": s.first_frame_image,
            "last_frame_image": s.last_frame_image,
            "video_url": s.video_url,
            "video_candidate_url": s.video_candidate_url,
            "video_failure": serialize_video_failure(s),
            "tts_audio_url": s.tts_audio_url,
            "composed_video_url": s.composed_video_url,
            "status": s.status,
        }
        for s in storyboards
    ]


@router.post("/generate")
async def generate_storyboards(req: StoryboardGenerateRequest, db: AsyncSession = Depends(get_db)):
    """从剧本生成分镜表"""
    episode = await db.get(Episode, req.episode_id)
    if not episode:
        raise HTTPException(404, "集不存在")
    if not episode.script_content:
        raise HTTPException(400, "该集还没有剧本，请先生成剧本")

    # 获取角色信息
    char_stmt = select(Character).where(Character.project_id == episode.project_id)
    char_result = await db.execute(char_stmt)
    characters = char_result.scalars().all()
    characters_text = "\n".join(f"- {c.name}: {c.role_type}, {c.personality}" for c in characters)

    # 构建角色名 → 一致性描述映射
    char_prompt_map = {
        c.name: "，".join(filter(None, [
            c.name,
            c.age or "",
            c.appearance or "",
            c.role_description or "",
        ]))[:300]
        for c in characters
    }

    # 获取场景信息用于场景一致性
    scene_stmt = select(Scene).where(Scene.project_id == episode.project_id)
    scene_result = await db.execute(scene_stmt)
    scenes = {s.name: s for s in scene_result.scalars().all()}
    scene_descriptions = "\n".join(
        f"- {s.name}: {s.location or ''}, {s.time_of_day or ''}, {s.description or ''}"
        for s in scenes.values()
    ) if scenes else ""

    # 先调用 AI 生成；成功后再替换旧分镜，避免 LLM 卡住时把已有分镜删光
    manager = AIManager(db)
    provider = await manager.get_text_provider()
    artist = StoryboardArtistAgent(provider)

    data = await artist.generate_storyboards(
        script_content=episode.script_content,
        episode_number=episode.episode_number,
        characters=characters_text,
        scene_descriptions=scene_descriptions,
    )

    storyboards_data = data.get("storyboards", [])
    if not storyboards_data:
        raw = data.get("raw_text", "")[:200]
        print(f"[storyboard] AI 未返回有效 JSON, raw: {raw}")
        raise HTTPException(500, f"分镜生成失败，AI 未返回有效数据。原始输出: {raw}")

    # 删除旧分镜（仅在新结果可用后）
    old_stmt = select(Storyboard).where(Storyboard.episode_id == req.episode_id)
    old_result = await db.execute(old_stmt)
    for sb in old_result.scalars().all():
        await db.delete(sb)
    await db.flush()

    for idx, sb_data in enumerate(storyboards_data):
        sb_char_names = sb_data.get("characters", [])

        # 一致性提示词：注入角色外貌描述 + 场景描述
        consistency_parts = [
            char_prompt_map[name]
            for name in sb_char_names
            if name in char_prompt_map
        ]
        consistency_prompt = build_character_consistency_prompt(consistency_parts)

        # 场景一致性：如果有场景描述，追加到 prompt
        scene_prompt = ""
        scene_id = None
        sb_scene = sb_data.get("scene", "")
        if sb_scene and sb_scene in scenes:
            s = scenes[sb_scene]
            scene_id = s.id
            scene_prompt = build_scene_prompt(s.location, s.time_of_day, s.description, s.atmosphere)
        elif sb_scene:
            scene_prompt = build_scene_prompt(sb_scene)
        elif scene_descriptions:
            for sname, s in scenes.items():
                if sname in (sb_data.get("description", "") or ""):
                    scene_id = s.id
                    scene_prompt = build_scene_prompt(s.location, s.time_of_day, s.description, s.atmosphere)
                    break

        prev_data = storyboards_data[idx - 1] if idx > 0 else None
        video_prompt = build_continuity_video_prompt(
            sb_data,
            prev_shot=prev_data,
            scene_prompt=scene_prompt,
            character_prompt=consistency_prompt,
        )
        image_prompt = sb_data.get("image_prompt") or build_continuity_image_prompt(
            sb_data,
            prev_shot=prev_data,
            scene_prompt=scene_prompt,
            character_prompt=consistency_prompt,
        )

        sb = Storyboard(
            episode_id=req.episode_id,
            scene_id=scene_id,
            shot_number=sb_data.get("shot_number", 0),
            title=sb_data.get("title", ""),
            shot_type=sb_data.get("shot_type", "中景"),
            angle=sb_data.get("angle", "平视"),
            movement=sb_data.get("movement", "固定"),
            action=sb_data.get("action", ""),
            dialogue=sb_data.get("dialogue", ""),
            description=sb_data.get("description", ""),
            duration=sb_data.get("duration", 3.0),
            image_prompt=image_prompt,
            video_prompt=video_prompt,
            first_frame_image=sb_data.get("first_frame_image") or "",
            status="prepped",
        )
        # 关联角色到分镜（用于视频生成时获取参考图）
        char_name_map = {c.name: c for c in characters}
        for cname in sb_char_names:
            if cname in char_name_map:
                sb.characters.append(char_name_map[cname])
        db.add(sb)

    await db.commit()

    return {"episode_id": req.episode_id, "count": len(storyboards_data)}
