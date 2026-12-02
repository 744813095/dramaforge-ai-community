"""项目制片预设 story_structure.comic_production。"""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select

from ...models.comic_production import ComicProductionRun
from ...models.project import Episode, Project
from ...models.task import AIConfig

_KEY = "comic_production"

DEFAULT_COMIC_PRODUCTION: dict[str, Any] = {
    "default_profile": "publish",
    "admission_wait_minutes": 0,
    "use_transitions": True,
    "multi_voice": True,
    "use_parallax": True,
    "include_bgm": True,
    "burn_subtitles": True,
    "skip_existing_images": True,
    "enable_ip_adapter": False,
    "gpu_queue": False,
    "hybrid_mode": True,
    "hybrid_max_clips": 4,
    "face_lock": True,
    "face_lock_max_retries": 2,
    "image_seed": None,
    "dense_storyboard": True,
    "min_shots": 12,
    "max_shots": 18,
    "lip_sync": False,
    "lip_sync_engine": "none",
    "lip_sync_on_hybrid_only": True,
    "enable_visual_director": True,
    "visual_director_name": None,
    "recipe_name": None,
}


def get_comic_production(project: Optional[Project]) -> dict[str, Any]:
    if not project or not project.story_structure:
        return dict(DEFAULT_COMIC_PRODUCTION)
    raw = project.story_structure.get(_KEY)
    if not isinstance(raw, dict):
        return dict(DEFAULT_COMIC_PRODUCTION)
    merged = dict(DEFAULT_COMIC_PRODUCTION)
    merged.update(raw)
    return merged


def infer_recipe_name_from_genre(genre: Optional[str]) -> Optional[str]:
    if not genre:
        return None

    recipe_matches = {
        recipe_name
        for keywords, recipe_name in (
            (("玄幻", "仙侠"), "xuanhuan"),
            (("都市", "职场"), "dushi"),
            (("甜宠", "恋爱"), "tianping"),
            (("悬疑", "推理"), "xuanyi"),
        )
        if any(keyword in genre for keyword in keywords)
    }
    return next(iter(recipe_matches)) if len(recipe_matches) == 1 else None


async def save_comic_production(db, project: Project, data: dict) -> dict:
    structure = dict(project.story_structure or {})
    structure[_KEY] = {**get_comic_production(project), **data}
    project.story_structure = structure
    await db.commit()
    await db.refresh(project)
    return structure[_KEY]


async def last_landscape_model_selection(db) -> tuple[dict, str]:
    """Read model choices from the latest landscape project with a completed export."""
    preset = Project.story_structure[_KEY]
    row = (await db.execute(
        select(Project.title, Project.story_structure)
        .join(Episode, Episode.project_id == Project.id)
        .join(ComicProductionRun, ComicProductionRun.episode_id == Episode.id)
        .where(Project.production_mode == "comic", preset["target"].as_string() == "landscape_drama",
               ComicProductionRun.stage == "compose", ComicProductionRun.status == "succeeded")
        .order_by(ComicProductionRun.completed_at.desc(), ComicProductionRun.created_at.desc())
        .limit(1)
    )).first()
    if not row:
        return {}, ""
    source = row.story_structure[_KEY]
    choices = {kind: source.get(f"{kind}_config_id") for kind in ("text", "video")}
    selected = (await db.execute(
        select(AIConfig.id, AIConfig.service_type).where(AIConfig.id.in_(list(choices.values())))
    )).all()
    valid = {f"{kind}_config_id": config_id for config_id, kind in selected if choices.get(kind) == config_id}
    return valid, row.title if valid else ""
