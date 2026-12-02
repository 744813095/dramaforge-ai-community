"""AI 模型测试场 — 独立测试文本/图片/视频/TTS 生成"""

from __future__ import annotations

import json
from typing import AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..ai.manager import AIManager, PROVIDER_CLASSES, SPECIALIZED_PROVIDERS
from ..ai.base import AIProviderConfig
from ..ai.providers.openai_compat import OpenAICompatProvider
from ..models.task import AIConfig

router = APIRouter(prefix="/api/playground", tags=["playground"])


# ── Request/Response Models ──


class TextGenerateRequest(BaseModel):
    prompt: str
    system_prompt: str = "你是 AI 助手，请根据用户输入回答问题。"
    temperature: float = 0.8
    max_tokens: int = 4096
    stream: bool = False
    config_id: Optional[int] = None


class ImageGenerateRequest(BaseModel):
    prompt: str
    size: str = "1024x1024"
    n: int = 1
    config_id: Optional[int] = None


class VideoGenerateRequest(BaseModel):
    prompt: str
    image_url: Optional[str] = None
    config_id: Optional[int] = None


class VideoTaskStatusRequest(BaseModel):
    task_id: str
    config_id: Optional[int] = None


class TTSRequest(BaseModel):
    text: str
    voice: Optional[str] = None
    config_id: Optional[int] = None


# ── Helper ──


async def _get_provider_config(
    db: AsyncSession,
    service_type: str,
    config_id: int | None,
) -> AIConfig:
    """根据 config_id 或默认配置获取 AI 配置"""
    if config_id is not None:
        stmt = select(AIConfig).where(
            AIConfig.id == config_id,
            AIConfig.service_type == service_type,
        )
        result = await db.execute(stmt)
        config = result.scalar_one_or_none()
        if not config:
            raise HTTPException(404, f"未找到 ID={config_id} 的 {service_type} 配置")
        return config
    # 取默认配置
    stmt = (
        select(AIConfig)
        .where(
            AIConfig.service_type == service_type,
            AIConfig.is_default == True,
        )
        .order_by(AIConfig.priority.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(
            400,
            f"未找到 {service_type} 类型的默认配置，请先在 AI 配置页面添加并设为默认",
        )
    return config


def _get_provider_instance(config: AIConfig):
    """从 AIConfig 创建 Provider 实例（兼容各 service_type）"""
    from ..ai.providers.video_provider import get_video_provider
    from ..ai.manager import SPECIALIZED_PROVIDERS

    pconfig = AIProviderConfig(
        provider=config.provider,
        base_url=config.base_url,
        api_key=config.api_key,
        model=config.model or "",
        endpoint=config.endpoint,
        extra_params=config.extra_params or {},
    )

    # 视频用独立 video provider
    if config.service_type == "video":
        return get_video_provider(pconfig)

    # 检查是否有专用 Provider（如 minimax+tts）
    specialized_cls = SPECIALIZED_PROVIDERS.get((config.provider, config.service_type))
    if specialized_cls:
        return specialized_cls(pconfig)

    # 通用 provider 映射（默认 OpenAICompatProvider）
    provider_cls = PROVIDER_CLASSES.get(config.provider, OpenAICompatProvider)
    return provider_cls(pconfig)


# ── Endpoints ──


@router.get("/configs")
async def list_playground_configs(
    service_type: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """列出可用的 AI 配置，可按 service_type 过滤"""
    stmt = select(AIConfig).order_by(AIConfig.service_type, AIConfig.is_default.desc())
    if service_type:
        stmt = stmt.where(AIConfig.service_type == service_type)
    result = await db.execute(stmt)
    configs = result.scalars().all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "provider": c.provider,
            "service_type": c.service_type,
            "model": c.model,
            "is_default": c.is_default,
        }
        for c in configs
    ]


@router.post("/generate-text")
async def generate_text(
    req: TextGenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """生成文本（支持流式 SSE）"""
    config = await _get_provider_config(db, "text", req.config_id)
    provider = _get_provider_instance(config)

    if req.stream:

        async def event_stream():
            try:
                async for chunk in provider.generate_text_stream(
                    system_prompt=req.system_prompt,
                    user_prompt=req.prompt,
                    temperature=req.temperature,
                    max_tokens=req.max_tokens,
                ):
                    yield f"data: {json.dumps({'content': chunk, 'done': False})}\n\n"
                yield f"data: {json.dumps({'content': '', 'done': True})}\n\n"
            except Exception as e:
                yield f"data: {json.dumps({'error': str(e)[:500], 'done': True})}\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    try:
        text = await provider.generate_text(
            system_prompt=req.system_prompt,
            user_prompt=req.prompt,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
        )
    except Exception as e:
        raise HTTPException(500, f"文本生成失败: {str(e)[:500]}")

    return {
        "text": text,
        "config": {
            "id": config.id,
            "name": config.name,
            "provider": config.provider,
            "model": config.model,
        },
    }


@router.post("/generate-image")
async def generate_image(
    req: ImageGenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """生成图片"""
    config = await _get_provider_config(db, "image", req.config_id)
    provider = _get_provider_instance(config)

    try:
        urls = await provider.generate_image(prompt=req.prompt, size=req.size, n=req.n)
    except Exception as e:
        raise HTTPException(500, f"图片生成失败: {str(e)[:300]}")

    return {
        "urls": urls,
        "config": {
            "id": config.id,
            "name": config.name,
            "provider": config.provider,
            "model": config.model,
        },
    }


@router.post("/generate-video")
async def generate_video(
    req: VideoGenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """提交视频生成任务"""
    config = await _get_provider_config(db, "video", req.config_id)
    provider = _get_provider_instance(config)

    try:
        result = await provider.generate_video(
            prompt=req.prompt,
            image_url=req.image_url,
        )
    except Exception as e:
        raise HTTPException(500, f"视频生成提交失败: {str(e)[:300]}")

    return {
        **result,
        "config_id": config.id,
        "config": {
            "id": config.id,
            "name": config.name,
            "provider": config.provider,
            "model": config.model,
        },
    }


@router.post("/video-task-status")
async def get_video_task_status(
    req: VideoTaskStatusRequest,
    db: AsyncSession = Depends(get_db),
):
    """查询视频生成任务状态"""
    config = await _get_provider_config(db, "video", req.config_id)
    provider = _get_provider_instance(config)

    try:
        result = await provider.check_video_task(req.task_id)
    except Exception as e:
        raise HTTPException(500, f"查询视频任务失败: {str(e)[:300]}")

    return result


@router.post("/synthesize-speech")
async def synthesize_speech(
    req: TTSRequest,
    db: AsyncSession = Depends(get_db),
):
    """语音合成（TTS）"""
    import uuid
    from pathlib import Path
    from ..config import STORAGE_DIR

    config = await _get_provider_config(db, "tts", req.config_id)
    provider = _get_provider_instance(config)

    # 生成输出路径
    tts_dir = STORAGE_DIR / "tts"
    tts_dir.mkdir(parents=True, exist_ok=True)
    output_path = str(tts_dir / f"playground_{uuid.uuid4().hex[:12]}.mp3")

    try:
        result_path = await provider.synthesize_speech(
            text=req.text,
            output_path=output_path,
            voice=req.voice,
        )
    except Exception as e:
        raise HTTPException(500, f"语音合成失败: {str(e)[:300]}")

    # 转为相对 URL
    relative_path = result_path.replace(str(STORAGE_DIR), "").lstrip("/")
    return {
        "audio_url": f"/storage/{relative_path}",
        "config": {
            "id": config.id,
            "name": config.name,
            "provider": config.provider,
            "model": config.model,
        },
    }
