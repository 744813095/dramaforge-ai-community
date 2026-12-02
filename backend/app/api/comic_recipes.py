"""Comic Recipes API: 剧集类型模板查询"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..services.comic.recipes import (
    get_recipe,
    list_recipes,
    recipe_prompt_suffix,
)

router = APIRouter(prefix="/api/comic", tags=["comic-recipes"])


class PreviewPromptRequest(BaseModel):
    focus_actor: str = ""


@router.get("/recipes")
def api_list_recipes() -> list[dict]:
    """返回前端下拉框用的精简列表"""
    return list_recipes()


@router.get("/recipes/{name}")
def api_get_recipe(name: str) -> dict:
    """获取单个完整 recipe"""
    try:
        recipe = get_recipe(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "name": recipe.name,
        "label": recipe.label,
        "description": recipe.description,
        "style": recipe.style,
        "lighting": recipe.lighting,
        "camera_default": recipe.camera_default,
        "min_shots": recipe.min_shots,
        "max_shots": recipe.max_shots,
        "negatives": list(recipe.negatives),
        "positives": list(recipe.positives),
        "palette": list(recipe.palette),
    }


@router.post("/recipes/{name}/preview-prompt")
def api_preview_prompt(name: str, body: PreviewPromptRequest) -> dict:
    """预览 recipe 的 prompt 尾缀"""
    try:
        suffix = recipe_prompt_suffix(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if body.focus_actor:
        suffix = suffix.replace("{focus_actor}", body.focus_actor)
    return {"prompt_suffix": suffix}
