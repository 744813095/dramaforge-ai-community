"""AI Provider 管理器 — 统一管理多个 AI 服务"""

from __future__ import annotations

from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession
from ..models.task import AIConfig
from .base import AIProviderConfig, BaseAIProvider
from .providers.openai_compat import OpenAICompatProvider
from .providers.xiaomi import XiaomiMiMoProvider
from .providers.minimax_tts import MiniMaxTTSProvider
from .providers.aigc2d import AIGC2DImageProvider
from .providers.qwen import QwenTextProvider, QwenImageProvider, QwenVideoProvider
from .providers.video_provider import get_video_provider


# Provider 工厂（仅 text/image 走这里；video 走 get_video_provider）
PROVIDER_CLASSES = {
    "openai": OpenAICompatProvider,
    "zhipu": OpenAICompatProvider,  # 智谱兼容 OpenAI 格式
    "minimax": OpenAICompatProvider,  # MiniMax 兼容（文本/图片）
    "agnes": OpenAICompatProvider,  # Agnes AI 兼容 OpenAI 格式
    "volcengine": OpenAICompatProvider,  # 火山引擎兼容
    "ali": OpenAICompatProvider,  # 阿里兼容
    "xiaomi": XiaomiMiMoProvider,  # 小米 MiMo
    "custom": OpenAICompatProvider,  # 任意 OpenAI 兼容接口
}

# 需要独立 Provider 的 (provider, service_type) 组合
SPECIALIZED_PROVIDERS: dict[tuple[str, str], type[BaseAIProvider]] = {
    ("minimax", "tts"): MiniMaxTTSProvider,
    ("aigc2d", "image"): AIGC2DImageProvider,
    # 千问按 service_type 走不同实现
    ("qwen", "text"): QwenTextProvider,
    ("qwen", "image"): QwenImageProvider,
}


class AIManager:
    """AI 服务管理器"""

    def __init__(self, db: AsyncSession):
        self.db = db
        self._providers: dict[str, BaseAIProvider] = {}

    def _get_provider(self, config: AIConfig) -> BaseAIProvider:
        """根据配置创建 Provider"""
        key = f"{config.id}:{config.provider}:{config.service_type}:{config.model or ''}"
        if key in self._providers:
            return self._providers[key]

        provider_config = AIProviderConfig(
            provider=config.provider,
            base_url=config.base_url,
            api_key=config.api_key,
            model=config.model or "",
            endpoint=config.endpoint,
            extra_params=config.extra_params,
            config_id=config.id,
        )
        if config.service_type == "video":
            provider = get_video_provider(provider_config)
        else:
            # 优先检查是否有专用 Provider
            specialized = SPECIALIZED_PROVIDERS.get(
                (config.provider, config.service_type)
            )
            provider_class = specialized or PROVIDER_CLASSES.get(
                config.provider, OpenAICompatProvider
            )
            provider = provider_class(provider_config)
        self._providers[key] = provider
        return provider

    async def get_provider_by_config_id(self, config_id: int) -> BaseAIProvider:
        """按配置主键获取精确 Provider，不回退到默认配置。"""
        from sqlalchemy import select

        stmt = select(AIConfig).where(AIConfig.id == config_id)
        result = await self.db.execute(stmt)
        config = result.scalar_one_or_none()

        if config is None:
            raise ValueError(f"未找到 AI 服务配置: {config_id}")

        return self._get_provider(config)

    async def get_text_provider(self, config_id: Optional[int] = None) -> BaseAIProvider:
        """获取文本生成 Provider；可指定 AI 配置 ID，否则用默认。"""
        from sqlalchemy import select

        if config_id is not None:
            stmt = select(AIConfig).where(
                AIConfig.id == config_id,
                AIConfig.service_type == "text",
            )
            result = await self.db.execute(stmt)
            config = result.scalar_one_or_none()
            if config is None:
                raise ValueError(f"文本 AI 配置不存在或类型不匹配：{config_id}")
            return self._get_provider(config)

        stmt = select(AIConfig).where(
            AIConfig.service_type == "text",
            AIConfig.is_default == True,
        )
        result = await self.db.execute(stmt)
        config = result.scalar_one_or_none()

        if config is None:
            raise ValueError("未配置默认文本 AI 服务，请在设置页面配置")

        return self._get_provider(config)

    async def get_image_provider(self) -> BaseAIProvider:
        """获取默认图片生成 Provider"""
        from sqlalchemy import select

        stmt = select(AIConfig).where(
            AIConfig.service_type == "image",
            AIConfig.is_default == True,
        )
        result = await self.db.execute(stmt)
        config = result.scalar_one_or_none()

        if config is None:
            raise ValueError("未配置默认图片 AI 服务")

        return self._get_provider(config)

    async def get_video_provider(
        self,
        config_id: Optional[int] = None,
    ) -> BaseAIProvider:
        """获取视频生成 Provider；可指定 AI 配置 ID，否则用默认。"""
        from sqlalchemy import select

        if config_id is not None:
            stmt = select(AIConfig).where(
                AIConfig.id == config_id,
                AIConfig.service_type == "video",
            )
        else:
            stmt = select(AIConfig).where(
                AIConfig.service_type == "video",
                AIConfig.is_default == True,
            )
        result = await self.db.execute(stmt)
        config = result.scalar_one_or_none()

        if config is None:
            if config_id is not None:
                raise ValueError(f"视频 AI 配置不存在或类型不匹配：{config_id}")
            raise ValueError("未配置默认视频 AI 服务，请在设置页面配置")

        return self._get_provider(config)

    async def get_tts_provider(self) -> BaseAIProvider:
        """获取默认语音合成 Provider"""
        from sqlalchemy import select

        stmt = select(AIConfig).where(
            AIConfig.service_type == "tts",
            AIConfig.is_default == True,
        )
        result = await self.db.execute(stmt)
        config = result.scalar_one_or_none()

        if config is None:
            raise ValueError("未配置默认语音合成 AI 服务")

        return self._get_provider(config)

    async def get_tts_provider_chain(self) -> BaseAIProvider:
        """获取 TTS 降级链：默认配置打头，其余 TTS 配置作为备用。

        单一 TTS 偶发限流/超时/空音频会毁掉整集配音；把所有 TTS 配置串成降级链，
        任一成功即返回。只有一个配置时直接返回该 provider（无额外开销）。
        """
        from sqlalchemy import select

        stmt = (
            select(AIConfig)
            .where(AIConfig.service_type == "tts")
            .order_by(AIConfig.is_default.desc(), AIConfig.id.asc())
        )
        result = await self.db.execute(stmt)
        configs = list(result.scalars().all())
        if not configs:
            raise ValueError("未配置默认语音合成 AI 服务")

        providers = [self._get_provider(c) for c in configs]
        if len(providers) == 1:
            return providers[0]
        from .providers.fallback_tts import FallbackTTSProvider

        return FallbackTTSProvider(providers)
