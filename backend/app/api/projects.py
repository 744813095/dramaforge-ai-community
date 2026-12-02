"""项目管理 API"""

from datetime import datetime
from typing import Literal, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.project import Project, Episode
from ..models.character import Character
from ..models.storyboard import Storyboard
from ..models.character_consistency import AssetProvenance
from ..services import character_guard as guard
from ..services.comic.production import DEFAULT_COMIC_PRODUCTION
from .schemas import ProjectDeleteRequest

router = APIRouter(prefix="/api/projects", tags=["projects"])


# ── Request Models ──

class ProjectCreate(BaseModel):
    title: str
    description: str = ""
    genre: str = ""
    audience: str = "全年龄"
    tone: str = "爽燃"
    ending_type: str = "大团圆"
    total_episodes: int = 60
    language: str = "zh-CN"
    opening_story: str = ""
    landscape_drama: bool = False
    recipe_name: Optional[str] = None
    reuse_landscape_models: bool = True
    target_seconds: int = Field(default=35, ge=15, le=600)
    production_mode: str = "video"  # video=短剧 | comic=漫剧
    recipe_name: Optional[Literal["xuanhuan", "dushi", "tianping", "xuanyi"]] = None


class ProjectUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    genre: Optional[str] = None
    audience: Optional[str] = None
    tone: Optional[str] = None
    ending_type: Optional[str] = None
    total_episodes: Optional[int] = None
    status: Optional[str] = None
    story_structure: Optional[dict] = None


# ── APIs ──

@router.get("")
async def list_projects(db: AsyncSession = Depends(get_db)):
    """获取项目列表"""
    stmt = select(Project).order_by(Project.updated_at.desc())
    result = await db.execute(stmt)
    projects = result.scalars().all()
    return [
        {
            "id": p.id,
            "title": p.title,
            "genre": p.genre,
            "audience": p.audience,
            "status": p.status,
            "total_episodes": p.total_episodes,
            "language": p.language,
            "production_mode": p.production_mode,
            "created_at": p.created_at.isoformat() if p.created_at else None,
            "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        }
        for p in projects
    ]


@router.post("")
async def create_project(data: ProjectCreate, db: AsyncSession = Depends(get_db)):
    """创建新项目。"""
    model_source = ""
    project_data = {
        "title": data.title,
        "description": data.description,
        "genre": data.genre,
        "audience": data.audience,
        "tone": data.tone,
        "ending_type": data.ending_type,
        "total_episodes": data.total_episodes,
        "language": data.language,
        "production_mode": data.production_mode,
    }
    if data.production_mode == "comic":
        project_data["story_structure"] = {
            "comic_production": {
                **DEFAULT_COMIC_PRODUCTION,
                "recipe_name": data.recipe_name,
            }
        }
    project = Project(**project_data)
    db.add(project)
    await db.flush()
    if data.production_mode == "comic":
        if data.landscape_drama:
            from ..services.comic.production import last_landscape_model_selection
            from ..services.comic.timing import landscape_shot_range
            min_shots, max_shots = landscape_shot_range(data.target_seconds)
            models = {}
            recipe = {}
            if data.recipe_name:
                from ..services.comic.recipes import get_recipe
                try:
                    recipe["recipe_name"] = get_recipe(data.recipe_name).name
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            if data.reuse_landscape_models:
                models, model_source = await last_landscape_model_selection(db)
            project.story_structure = {"comic_production": {
                "target": "landscape_drama", "target_seconds": data.target_seconds,
                "min_shots": min_shots, "max_shots": max_shots, **models, **recipe,
            }}
        if data.opening_story.strip():
            db.add(Episode(project_id=project.id, episode_number=1, title=data.title,
                           script_content=data.opening_story.strip(), status="written"))
        await db.flush()
    await db.refresh(project)
    return {"id": project.id, "title": project.title, "status": project.status,
            "production_mode": project.production_mode, "model_source": model_source}


@router.get("/{project_id}")
async def get_project(project_id: int, db: AsyncSession = Depends(get_db)):
    """获取项目详情（含统计数据）。"""
    stmt = select(Project).where(Project.id == project_id)
    result = await db.execute(stmt)
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(404, "项目不存在")

    # 统计剧集
    ep_stmt = select(Episode).where(Episode.project_id == project_id)
    ep_result = await db.execute(ep_stmt)
    episodes = list(ep_result.scalars().all())
    script_count = sum(1 for ep in episodes if ep.script_content and ep.script_content.strip())
    ep_ids = {ep.id for ep in episodes}

    # 统计分镜
    sb_stmt = select(Storyboard).where(Storyboard.episode_id.in_(ep_ids))
    sb_result = await db.execute(sb_stmt)
    storyboards = sb_result.scalars().all()
    storyboard_count = len(list(storyboards))
    composed_urls = {sb.composed_video_url for sb in storyboards if sb.composed_video_url}
    composed_count = len(composed_urls)

    # 质量分
    quality_values = [ep.quality_score for ep in episodes if ep.quality_score]
    if isinstance(quality_values, list) and quality_values:
        import statistics
        quality_average = round(statistics.mean([float(v) for v in quality_values if isinstance(v, (int, float))]), 1) if any(isinstance(v, (int, float)) for v in quality_values) else None
    else:
        quality_average = None

    return {
        "id": project.id,
        "title": project.title,
        "description": project.description,
        "genre": project.genre,
        "audience": project.audience,
        "tone": project.tone,
        "ending_type": project.ending_type,
        "total_episodes": project.total_episodes,
        "language": project.language,
        "production_mode": project.production_mode,
        "status": project.status,
        "story_structure": project.story_structure,
        "script_count": script_count,
        "storyboard_count": storyboard_count,
        "composed_count": composed_count,
        "quality_average": quality_average,
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "updated_at": project.updated_at.isoformat() if project.updated_at else None,
    }


@router.put("/{project_id}")
async def update_project(
    project_id: int,
    data: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
):
    """更新项目"""
    stmt = select(Project).where(Project.id == project_id)
    result = await db.execute(stmt)
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(404, "项目不存在")

    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(project, key, value)
    project.updated_at = datetime.utcnow()

    return {"message": "更新成功"}


@router.delete("/{project_id}")
async def delete_project(
    project_id: int,
    data: ProjectDeleteRequest = ProjectDeleteRequest(),
    db: AsyncSession = Depends(get_db),
):
    """删除项目（角色正典删除入口；P0-B §4.5）。

    先校验 target set 覆盖项目全部角色，逐个 ``guard_sheet_writable``；
    全部通过才标相关 current provenance stale 并删除。任一角色 confirmed
    或 CAS 陈旧，整笔回滚（依赖 get_db 异常回滚），不删除项目。
    """
    project = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    if not project:
        raise guard.ProjectNotFound(f"project {project_id} not found")

    project_chars = (
        await db.execute(select(Character).where(Character.project_id == project_id))
    ).scalars().all()
    project_ids = {c.id for c in project_chars}
    target_ids = [t.character_id for t in data.character_targets]

    if project_ids:
        if len(target_ids) != len(set(target_ids)):
            raise guard.TargetSetMismatch("duplicate character_id in targets")
        if set(target_ids) != project_ids:
            raise guard.TargetSetMismatch(
                "character_targets must exactly cover the project's characters",
                details={
                    "project_id": project_id,
                    "expected": sorted(project_ids),
                    "received": sorted(target_ids),
                },
            )
        for t in data.character_targets:
            await guard.guard_sheet_writable(
                db,
                t.character_id,
                expected_sheet_revision=t.expected_sheet_revision,
                expected_row_version=t.expected_row_version,
            )
        await db.execute(
            update(AssetProvenance)
            .where(
                AssetProvenance.character_id.in_(project_ids),
                AssetProvenance.is_current == True,  # noqa: E712
            )
            .values(is_stale=True, stale_reason="project_deleted")
        )

    await db.delete(project)
    return {"message": "删除成功", "project_id": project_id, "deleted_characters": sorted(project_ids)}


# ── Episode APIs ──

@router.get("/{project_id}/episodes")
async def list_episodes(project_id: int, db: AsyncSession = Depends(get_db)):
    """获取分集列表"""
    stmt = select(Episode).where(Episode.project_id == project_id).order_by(Episode.episode_number)
    result = await db.execute(stmt)
    episodes = result.scalars().all()
    return [
        {
            "id": ep.id,
            "episode_number": ep.episode_number,
            "title": ep.title,
            "status": ep.status,
            "quality_score": ep.quality_score,
            "has_script": bool(ep.script_content),
            "updated_at": ep.updated_at.isoformat() if ep.updated_at else None,
        }
        for ep in episodes
    ]


@router.get("/{project_id}/episodes/{episode_number}")
async def get_episode(project_id: int, episode_number: int, db: AsyncSession = Depends(get_db)):
    """获取单集详情"""
    stmt = select(Episode).where(
        Episode.project_id == project_id,
        Episode.episode_number == episode_number,
    )
    result = await db.execute(stmt)
    episode = result.scalars().first()
    if not episode:
        raise HTTPException(404, "分集不存在")
    return {
        "id": episode.id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "outline": episode.outline,
        "script_content": episode.script_content,
        "status": episode.status,
        "quality_score": episode.quality_score,
        "review_notes": episode.review_notes,
    }
