"""AI 配置管理 API"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from openai import AsyncOpenAI

from ..database import get_db
from ..models.task import AIConfig
from ..ai.providers.aigc2d import normalize_aigc2d_base_url
from ..ai.providers.duoyuanx import normalize_duoyuanx_base_url

router = APIRouter(prefix="/api/settings", tags=["settings"])


class AIConfigCreate(BaseModel):
    name: str
    provider: str
    base_url: str
    api_key: str
    model: str = ""
    endpoint: Optional[str] = None
    service_type: str
    is_default: bool = False
    extra_params: Optional[dict] = None


class AIConfigUpdate(BaseModel):
    name: Optional[str] = None
    provider: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None
    endpoint: Optional[str] = None
    service_type: Optional[str] = None
    is_default: Optional[bool] = None
    extra_params: Optional[dict] = None


def _mask_key(key: str) -> str:
    if not key or len(key) <= 8:
        return "****"
    return key[:6] + "..." + key[-4:]


XIAOMI_TEXT_MODELS = [
    {"id": "mimo-v2.5-pro", "name": "mimo-v2.5-pro (复杂推理/长文档)"},
    {"id": "mimo-v2-pro", "name": "mimo-v2-pro"},
    {"id": "mimo-v2.5", "name": "mimo-v2.5 (全模态理解)"},
    {"id": "mimo-v2-omni", "name": "mimo-v2-omni"},
    {"id": "mimo-v2-flash", "name": "mimo-v2-flash (高并发/低成本)"},
]

XIAOMI_TTS_MODELS = [
    {"id": "mimo-v2.5-tts", "name": "mimo-v2.5-tts (预置音色)"},
    {"id": "mimo-v2.5-tts-voiceclone", "name": "mimo-v2.5-tts-voiceclone (音色克隆)"},
    {"id": "mimo-v2.5-tts-voicedesign", "name": "mimo-v2.5-tts-voicedesign (音色设计)"},
    {"id": "mimo-v2-tts", "name": "mimo-v2-tts"},
]

AIGC2D_IMAGE_MODELS = [
    {"id": "kling-v2", "name": "Kling Image 2.x（默认，多图参考）"},
    {"id": "kling-image-o1", "name": "Kling Omni Image O1"},
]

AIGC2D_VIDEO_MODELS = [
    {"id": "kling-v3", "name": "Kling V3（默认）"},
    {"id": "kling-v2-6", "name": "Kling V2.6"},
    {"id": "kling-v2-5-turbo", "name": "Kling V2.5 Turbo"},
]

DUOYUANX_VIDEO_MODELS = [
    {
        "id": "kling-3.0-omni-720p-ref-mute",
        "name": "Kling 3.0 Omni 720P 参考图静音",
    },
]

AIGC2D_SERVICE_TYPES = {"image", "video"}


def _validate_aigc2d_service_type(provider: str, service_type: str) -> None:
    if provider == "aigc2d" and service_type not in AIGC2D_SERVICE_TYPES:
        raise HTTPException(400, "AIGC2D 本次仅支持图片和视频配置")


def _validate_specialized_service_type(provider: str, service_type: str) -> None:
    _validate_aigc2d_service_type(provider, service_type)
    if provider == "duoyuanx" and service_type != "video":
        raise HTTPException(400, "多元星本次仅支持视频配置")


def _parse_models_response(result: dict) -> list[dict]:
    """Normalize OpenAI-compatible and provider-specific model list responses."""
    models = []
    if "data" in result:
        for model in result["data"]:
            model_id = model.get("id", "")
            models.append({"id": model_id, "name": model_id.replace("/", " / ")})
    elif "models" in result:
        for model in result["models"]:
            models.append(
                {
                    "id": model.get("id", model.get("name", "")),
                    "name": model.get("name", model.get("id", "")),
                }
            )
    return models


def _preset_models_for(data: AIConfigCreate) -> Optional[tuple[list[dict], str]]:
    """Fallback model hints for providers whose official model-list endpoint fails."""
    if data.provider == "duoyuanx":
        if data.service_type == "video":
            return DUOYUANX_VIDEO_MODELS, "已使用多元星 Kling 视频预设模型"
        return [], "多元星本次仅支持视频配置"

    if data.provider == "aigc2d":
        if data.service_type == "image":
            return AIGC2D_IMAGE_MODELS, "已使用 AIGC2D 可灵图片预设模型"
        if data.service_type == "video":
            return AIGC2D_VIDEO_MODELS, "已使用 AIGC2D 可灵视频预设模型"
        return [], "AIGC2D 本次仅支持图片和视频配置"

    if data.provider == "xiaomi":
        if data.service_type in ("image", "video"):
            models = []
        else:
            models = (
                XIAOMI_TTS_MODELS if data.service_type == "tts" else XIAOMI_TEXT_MODELS
            )
        return models, "官方模型列表接口不可用，已使用小米 MiMo 预设模型列表"

    if data.provider == "minimax":
        models = [
            {"id": "MiniMax-M2.7", "name": "MiniMax-M2.7"},
            {"id": "MiniMax-Text-01", "name": "MiniMax-Text-01"},
        ]
        if data.service_type == "video":
            models = [
                {"id": "MiniMax-Hailuo-01", "name": "MiniMax-Hailuo-01 (视频生成)"},
                {"id": "MiniMax-Hailuo-02", "name": "MiniMax-Hailuo-02 (视频生成)"},
            ]
        elif data.service_type == "image":
            models = [
                {"id": "minimax-image-01", "name": "MiniMax-Image-01 (图片生成)"},
            ]
        return models, "官方模型列表接口不可用，已使用 MiniMax 预设模型列表"

    if data.provider == "agnes":
        # Agnes AI 是 OpenAI 兼容接口，官方模型矩阵覆盖文本/图片/视频。
        # 优先让 /models 返回最新列表；这里仅在官方接口不可用时作为 fallback。
        if data.service_type == "video":
            return [
                {
                    "id": "agnes-video-v2.0",
                    "name": "agnes-video-v2.0 (视频生成，文生视频/图生视频)",
                },
            ], "官方模型列表接口不可用，已使用 Agnes AI 预设视频模型列表"
        if data.service_type == "image":
            return [
                {
                    "id": "agnes-image-2.1-flash",
                    "name": "agnes-image-2.1-flash (高密度图像生成与编辑)",
                },
                {
                    "id": "agnes-image-2.0-flash",
                    "name": "agnes-image-2.0-flash (快速文生图/图生图)",
                },
            ], "官方模型列表接口不可用，已使用 Agnes AI 预设图片模型列表"
        if data.service_type == "text":
            return [
                {
                    "id": "agnes-2.0-flash",
                    "name": "agnes-2.0-flash (推理/代码/工具调用/Agent)",
                },
                {
                    "id": "agnes-1.5-flash",
                    "name": "agnes-1.5-flash (通用对话与内容生成)",
                },
            ], "官方模型列表接口不可用，已使用 Agnes AI 预设文本模型列表"
        return [], "官方模型列表接口不可用，请手动输入 Agnes AI 模型名称"

    if data.provider == "kling":
        if data.service_type == "video":
            return [
                {"id": "kling-v2.6-std", "name": "KLING 2.6 标准版"},
                {"id": "kling-v2.6-pro", "name": "KLING 2.6 专业版"},
                {"id": "kling-v2.0-std", "name": "KLING 2.0 标准版"},
                {"id": "kling-v2.0-pro", "name": "KLING 2.0 专业版"},
            ], "官方模型列表接口不可用，已使用 Kling 预设视频模型列表"
        return [], "官方模型列表接口不可用，Kling 目前仅预设视频生成模型"

    if data.provider == "jimeng":
        if data.service_type == "video":
            return [
                {"id": "doubao-seedance-2-0", "name": "Seedance 2.0 (最新)"},
                {"id": "doubao-seedance-1-0", "name": "Seedance 1.0 (标准版)"},
                {
                    "id": "doubao-seedance-1-0-lite",
                    "name": "Seedance 1.0 Lite (轻量版)",
                },
            ], "官方模型列表接口不可用，已使用火山引擎 Seedance 预设视频模型列表"
        return [], "官方模型列表接口不可用，火山引擎 Seedance 目前仅预设视频生成模型"

    if data.provider == "zhipu":
        if data.service_type == "video":
            return [
                {"id": "cogvideox", "name": "CogVideoX (视频生成)"},
                {"id": "cogvideox-2", "name": "CogVideoX-2 (视频生成)"},
                {"id": "CogVideoX-Flash", "name": "CogVideoX-Flash (免费视频生成)"},
            ], "官方模型列表接口不可用，已使用智谱预设视频模型列表"
        if data.service_type == "image":
            return [
                {"id": "CogView-3-Flash", "name": "CogView-3-Flash (免费图片生成)"},
                {"id": "CogView-3-Plus", "name": "CogView-3-Plus (图片生成)"},
                {"id": "CogView-4", "name": "CogView-4 (最新图片生成)"},
            ], "官方模型列表接口不可用，已使用智谱预设图片模型列表"

    return None


@router.get("/ai-configs")
async def list_ai_configs(db: AsyncSession = Depends(get_db)):
    stmt = select(AIConfig).order_by(AIConfig.service_type, AIConfig.priority.desc())
    result = await db.execute(stmt)
    configs = result.scalars().all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "provider": c.provider,
            "base_url": c.base_url,
            "api_key_masked": _mask_key(c.api_key),
            "model": c.model,
            "service_type": c.service_type,
            "is_default": c.is_default,
        }
        for c in configs
    ]


@router.get("/ai-configs/{config_id}")
async def get_ai_config(config_id: int, db: AsyncSession = Depends(get_db)):
    """获取单个配置详情（编辑用，返回脱敏 key + 完整 key）"""
    stmt = select(AIConfig).where(AIConfig.id == config_id)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(404, "配置不存在")
    return {
        "id": config.id,
        "name": config.name,
        "provider": config.provider,
        "base_url": config.base_url,
        "api_key": config.api_key,
        "api_key_masked": _mask_key(config.api_key),
        "model": config.model,
        "endpoint": config.endpoint,
        "service_type": config.service_type,
        "is_default": config.is_default,
        "extra_params": config.extra_params,
    }


@router.post("/ai-configs")
async def create_ai_config(data: AIConfigCreate, db: AsyncSession = Depends(get_db)):
    _validate_specialized_service_type(data.provider, data.service_type)
    if data.is_default:
        stmt = select(AIConfig).where(
            AIConfig.service_type == data.service_type,
            AIConfig.is_default == True,
        )
        result = await db.execute(stmt)
        for existing in result.scalars().all():
            existing.is_default = False

    config = AIConfig(**data.model_dump())
    db.add(config)
    await db.flush()
    return {"id": config.id, "message": "创建成功"}


@router.put("/ai-configs/{config_id}")
async def update_ai_config(
    config_id: int, data: AIConfigUpdate, db: AsyncSession = Depends(get_db)
):
    stmt = select(AIConfig).where(AIConfig.id == config_id)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(404, "配置不存在")

    update_data = data.model_dump(exclude_unset=True)
    if "provider" in update_data and not update_data["provider"]:
        raise HTTPException(400, "提供商不能为空")
    if "service_type" in update_data and not update_data["service_type"]:
        raise HTTPException(400, "用途不能为空")
    _validate_specialized_service_type(
        update_data["provider"] if "provider" in update_data else config.provider,
        (
            update_data["service_type"]
            if "service_type" in update_data
            else config.service_type
        ),
    )

    if update_data.get("is_default"):
        def_stmt = select(AIConfig).where(
            AIConfig.service_type
            == (update_data.get("service_type") or config.service_type),
            AIConfig.is_default == True,
            AIConfig.id != config_id,
        )
        def_result = await db.execute(def_stmt)
        for existing in def_result.scalars().all():
            existing.is_default = False

    for key, value in update_data.items():
        setattr(config, key, value)

    return {"message": "更新成功"}


@router.delete("/ai-configs/{config_id}")
async def delete_ai_config(config_id: int, db: AsyncSession = Depends(get_db)):
    stmt = select(AIConfig).where(AIConfig.id == config_id)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(404, "配置不存在")
    await db.delete(config)
    return {"message": "删除成功"}


@router.post("/ai-configs/test")
async def test_ai_config(data: AIConfigCreate):
    """测试 AI 配置是否可用"""
    import httpx

    _validate_specialized_service_type(data.provider, data.service_type)
    try:
        if data.provider in {"aigc2d", "duoyuanx"}:
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {data.api_key}",
            }
            if data.provider == "aigc2d":
                base_url = normalize_aigc2d_base_url(data.base_url)
                models_url = f"{base_url}/v1/models"
                success_message = (
                    "AIGC2D 连接成功，API Key 可用（未发起付费生成）"
                )
            else:
                base_url = normalize_duoyuanx_base_url(data.base_url)
                models_url = f"{base_url}/models"
                success_message = (
                    "多元星连接成功，API Key 可用（未发起付费生成）"
                )
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(models_url, headers=headers)
                response.raise_for_status()
            return {
                "success": True,
                "message": success_message,
            }

        if data.service_type == "text":
            # 构建请求头
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {data.api_key}",
            }

            # 构建请求体
            payload = {
                "model": data.model,
                "messages": [{"role": "user", "content": "回复ok"}],
                "max_tokens": 10,
            }
            if data.provider == "xiaomi":
                headers["api-key"] = data.api_key
                payload.pop("max_tokens", None)
                payload["max_completion_tokens"] = 10

            # 根据 provider 选择正确的端点
            url = data.base_url.rstrip("/")
            if data.provider == "minimax":
                # MiniMax 使用不同的端点
                url = f"{url}/text/chatcompletion_v2"
            else:
                # OpenAI 兼容接口
                url = f"{url}/chat/completions"

            # 发送请求
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                result = resp.json()

                # 提取回复
                reply = ""
                if "choices" in result and result["choices"]:
                    reply = result["choices"][0].get("message", {}).get("content", "")

                return {
                    "success": True,
                    "message": f"连接成功！模型回复: {reply[:50]}",
                    "model_info": result.get("model", data.model),
                }
        elif data.service_type == "tts":
            if data.provider == "xiaomi":
                headers = {
                    "Content-Type": "application/json",
                    "api-key": data.api_key,
                    "Authorization": f"Bearer {data.api_key}",
                }
                payload = {
                    "model": data.model or "mimo-v2.5-tts",
                    "messages": [
                        {"role": "user", "content": "自然、清晰、短剧对白测试音色。"},
                        {"role": "assistant", "content": "小米语音合成测试成功。"},
                    ],
                    "audio": {
                        "format": (data.extra_params or {}).get("format", "wav"),
                        "voice": (data.extra_params or {}).get("voice", "mimo_default"),
                    },
                }
                url = f"{data.base_url.rstrip('/')}/chat/completions"
                async with httpx.AsyncClient(timeout=60.0) as client:
                    resp = await client.post(url, headers=headers, json=payload)
                    resp.raise_for_status()
                    result = resp.json()
                audio = (
                    result.get("choices", [{}])[0].get("message", {}).get("audio", {})
                )
                if not audio.get("data"):
                    return {
                        "success": False,
                        "message": "连接成功，但未返回音频数据，请检查模型和音色",
                    }
                return {"success": True, "message": "小米 TTS 连接成功，已返回音频数据"}
            return {
                "success": True,
                "message": "已保存配置（该 TTS 提供商暂不支持在线试听测试）",
            }
        elif data.service_type == "image":
            # 图片生成测试
            client = AsyncOpenAI(base_url=data.base_url, api_key=data.api_key)
            resp = await client.images.generate(
                model=data.model or "CogView-3-Flash",
                prompt="a red circle on white background",
                size="1024x1024",
                n=1,
            )
            return {
                "success": True,
                "message": "图片生成接口连接成功！",
            }
        else:
            return {
                "success": True,
                "message": f"已保存配置（{data.service_type} 类型暂不支持在线测试）",
            }
    except httpx.HTTPStatusError as e:
        error_msg = str(e)
        if e.response.status_code == 401:
            hint = "API Key 无效或已过期"
        elif e.response.status_code == 404:
            hint = "模型名称不存在或 Base URL 错误"
        elif e.response.status_code == 429:
            hint = "请求频率超限，但连接正常"
        else:
            hint = f"HTTP {e.response.status_code}: {error_msg[:200]}"

        return {
            "success": False,
            "message": f"测试失败: {hint}",
        }
    except Exception as e:
        error_msg = str(e)
        if "timeout" in error_msg.lower():
            hint = "请求超时，请检查网络连接"
        elif "Connection" in error_msg:
            hint = "无法连接到服务器，请检查 Base URL"
        else:
            hint = error_msg[:200]

        return {
            "success": False,
            "message": f"测试失败: {hint}",
        }


@router.post("/ai-configs/{config_id}/test")
async def test_existing_ai_config(config_id: int, db: AsyncSession = Depends(get_db)):
    """测试已有配置是否可用"""
    stmt = select(AIConfig).where(AIConfig.id == config_id)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()
    if not config:
        raise HTTPException(404, "配置不存在")

    fake_data = AIConfigCreate(
        name=config.name,
        provider=config.provider,
        base_url=config.base_url,
        api_key=config.api_key,
        model=config.model or "",
        service_type=config.service_type,
        is_default=config.is_default,
    )
    return await test_ai_config(fake_data)


@router.post("/ai-configs/models")
async def get_models_list(data: AIConfigCreate):
    """获取模型列表"""
    import httpx

    _validate_specialized_service_type(data.provider, data.service_type)
    fallback = _preset_models_for(data)
    if data.provider in {"aigc2d", "duoyuanx"} and fallback:
        models, message = fallback
        return {
            "success": True,
            "models": models,
            "message": message,
        }
    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {data.api_key}",
        }
        if data.provider == "xiaomi":
            headers["api-key"] = data.api_key

        url = f"{data.base_url.rstrip('/')}/models"

        # 发送请求
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            result = resp.json()

            models = _parse_models_response(result)

            return {
                "success": True,
                "models": models,
                "message": f"获取到 {len(models)} 个模型",
            }

    except httpx.HTTPStatusError as e:
        if fallback:
            models, message = fallback
            return {
                "success": True,
                "models": models,
                "message": message,
            }
        error_msg = str(e)
        if e.response.status_code == 401:
            hint = "API Key 无效或已过期"
        elif e.response.status_code == 404:
            hint = "模型列表接口不存在，请手动输入模型名称"
        else:
            hint = f"HTTP {e.response.status_code}"

        return {
            "success": False,
            "models": [],
            "message": f"获取模型列表失败: {hint}",
        }
    except Exception as e:
        if fallback:
            models, message = fallback
            return {
                "success": True,
                "models": models,
                "message": message,
            }
        return {
            "success": False,
            "models": [],
            "message": f"获取模型列表失败: {str(e)[:200]}",
        }
