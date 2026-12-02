"""
Agnes Video 2.5 提示词模板 API。

POST /api/agnes-prompt/preview        单条预览
POST /api/agnes-prompt/preview-batch  批量预览（多镜头一次出全套）
GET  /api/agnes-prompt/presets        列出 DramaForge 业务预设
GET  /api/agnes-prompt/skeleton       返回三段式骨架（前端空模板）
"""

from __future__ import annotations

import hashlib

from fastapi import APIRouter, HTTPException

from ..services.agnes_prompt import (
    CAMERA_MOVES,
    MATERIAL_ROLES,
    SHOT_SCALES,
    AgnesPromptError,
    AgnesPromptRequest,
    Material,
    Shot,
    build_agnes_prompt,
)
from ..api.schemas.agnes_prompt import (
    AgnesPresetSchema,
    AgnesPromptBatchResponse,
    AgnesPromptBatchSchema,
    AgnesPromptRequestSchema,
    AgnesPromptResponse,
)


router = APIRouter(prefix="/api/agnes-prompt", tags=["agnes-prompt"])


# DramaForge 业务预设：覆盖漫剧/带货/MV 三类核心场景
_PRESETS: list[AgnesPresetSchema] = [
    AgnesPresetSchema(
        key="comic_vertical",
        label="漫剧竖屏（9:16，写实电影质感）",
        style="写实电影质感",
        aspect_ratio="9:16",
        is_one_cut=False,
        no_bgm=True,
        description="漫剧主配方：多分镜，竖屏，无 BGM，留人声对白位。",
    ),
    AgnesPresetSchema(
        key="comic_horizontal",
        label="漫剧横屏（16:9，国漫彩漫风格）",
        style="国漫彩漫风格, 鲜明色彩, 干净线条, 电影感光影",
        aspect_ratio="16:9",
        is_one_cut=False,
        no_bgm=True,
        description="横屏漫剧（西瓜/B站投放）。",
    ),
    AgnesPresetSchema(
        key="ecommerce_short",
        label="带货短视频（9:16，写实电影质感）",
        style="写实广告片质感, 干净布光, 产品高光",
        aspect_ratio="9:16",
        is_one_cut=False,
        no_bgm=True,
        description="带货主配方：多分镜，强调产品特写与人物互动。",
    ),
    AgnesPresetSchema(
        key="mv_lipsync",
        label="MV 对口型（16:9）",
        style="日系清新写真质感, 胶片颗粒",
        aspect_ratio="16:9",
        is_one_cut=True,
        no_bgm=False,
        description="MV：音频复用 + 一镜到底 + 对口型。",
    ),
    AgnesPresetSchema(
        key="cinematic_onecut",
        label="一镜到底电影感（9:16）",
        style="写实电影质感, 一镜到底, 浅景深",
        aspect_ratio="9:16",
        is_one_cut=True,
        no_bgm=True,
        description="短剧开场一镜到底片段。",
    ),
]


def _fingerprint(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


def _request_from_schema(schema: AgnesPromptRequestSchema) -> AgnesPromptRequest:
    return AgnesPromptRequest(
        mode=schema.mode,
        duration_sec=schema.duration_sec,
        aspect_ratio=schema.aspect_ratio,
        style=schema.style,
        is_one_cut=schema.is_one_cut,
        subject=schema.subject,
        location=schema.location,
        event=schema.event,
        camera_special=schema.camera_special,
        materials=[
            Material(
                index=m.index,
                kind=m.kind,
                role=m.role,
                description=m.description,
                is_keyframe_head=m.is_keyframe_head,
                is_keyframe_tail=m.is_keyframe_tail,
                audio_lyrics=m.audio_lyrics,
            )
            for m in schema.materials
        ],
        shots=[
            Shot(
                start_sec=s.start_sec,
                end_sec=s.end_sec,
                scale=s.scale,
                camera=s.camera,
                action=s.action,
                dialogue=s.dialogue,
                dialogue_is_offscreen=s.dialogue_is_offscreen,
                continues_from_prev=s.continues_from_prev,
                sound=s.sound,
                no_bgm=s.no_bgm,
            )
            for s in schema.shots
        ],
        no_bgm=schema.no_bgm,
        no_readable_text=schema.no_readable_text,
        no_extra_people=schema.no_extra_people,
        extras=list(schema.extras),
    )


def _build_response(req: AgnesPromptRequest) -> AgnesPromptResponse:
    try:
        prompt = build_agnes_prompt(req)
    except AgnesPromptError as exc:
        raise HTTPException(status_code=422, detail=f"Agnes 提示词构造失败：{exc}") from exc
    return AgnesPromptResponse(
        prompt=prompt,
        mode=req.mode,
        duration_sec=req.duration_sec,
        aspect_ratio=req.aspect_ratio,
        fingerprint=_fingerprint(prompt),
        word_count=len(prompt),
    )


@router.get("/presets")
async def list_presets() -> list[AgnesPresetSchema]:
    return _PRESETS


@router.get("/skeleton")
async def skeleton() -> dict:
    """返回前端可填充的空模板（含可用标签）。"""
    return {
        "materials": [
            {"index": 1, "kind": "image", "role": MATERIAL_ROLES[0], "description": ""},
        ],
        "shots": [
            {"start_sec": 0, "end_sec": 3, "scale": "远景", "camera": "推进",
             "action": "", "dialogue": "", "sound": ""},
            {"start_sec": 3, "end_sec": 6, "scale": "中景", "camera": "固定",
             "action": "", "dialogue": "", "sound": ""},
        ],
        "shot_scales": list(SHOT_SCALES),
        "camera_moves": list(CAMERA_MOVES),
        "material_roles": list(MATERIAL_ROLES),
        "presets": [p.model_dump() for p in _PRESETS],
    }


@router.post("/preview", response_model=AgnesPromptResponse)
async def preview_prompt(schema: AgnesPromptRequestSchema) -> AgnesPromptResponse:
    return _build_response(_request_from_schema(schema))


@router.post("/preview-batch", response_model=AgnesPromptBatchResponse)
async def preview_batch(schema: AgnesPromptBatchSchema) -> AgnesPromptBatchResponse:
    out: list[AgnesPromptResponse] = []
    for item in schema.items:
        out.append(_build_response(_request_from_schema(item)))
    return AgnesPromptBatchResponse(items=out)


__all__ = ["router"]
