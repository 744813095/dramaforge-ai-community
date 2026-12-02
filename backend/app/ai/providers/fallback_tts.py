"""TTS 降级链：主 provider 失败或产出空音频时，自动切到备用 provider。

用途：短剧/漫剧配音是成片必需环节，单一 TTS provider 偶发限流、超时或返回
空音频会直接毁掉整集。把多个 TTS 配置串成降级链，任一成功即返回，全部失败才抛错，
交由上层质检闭环处理。
"""
from __future__ import annotations

import logging
import os
from typing import Optional

from ..base import BaseAIProvider

logger = logging.getLogger(__name__)


class FallbackTTSProvider(BaseAIProvider):
    """按顺序尝试多个 TTS provider，直到一个成功产出非空音频。

    - 单个 provider 内部先重试 ``max_attempts_each`` 次（应对偶发限流/超时）
    - 校验产物存在且非空（防静音/0 字节）
    - 全部 provider 全部尝试都失败才向上抛错
    """

    def __init__(self, providers: list[BaseAIProvider], *, max_attempts_each: int = 2):
        if not providers:
            raise ValueError("FallbackTTSProvider 至少需要一个 provider")
        # 复用主 provider 的 config，兼容读取 provider.config 的调用方。
        super().__init__(providers[0].config)
        self._providers = providers
        self._max_attempts_each = max(1, max_attempts_each)

    async def synthesize_speech(
        self,
        text: str,
        output_path: str,
        voice: Optional[str] = None,
        style_prompt: Optional[str] = None,
    ) -> str:
        errors: list[str] = []
        for idx, provider in enumerate(self._providers):
            name = getattr(getattr(provider, "config", None), "provider", f"#{idx}")
            for attempt in range(1, self._max_attempts_each + 1):
                try:
                    result = await provider.synthesize_speech(
                        text, output_path, voice=voice, style_prompt=style_prompt
                    )
                    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                        if idx > 0 or attempt > 1:
                            logger.info("TTS 降级命中：%s 第 %d 次成功", name, attempt)
                        return result
                    raise RuntimeError("TTS 产物为空")
                except Exception as exc:  # noqa: BLE001 - 逐个 provider 兜底
                    errors.append(f"{name}#{attempt}:{str(exc)[:80]}")
                    logger.warning("TTS %s 第 %d 次失败：%s", name, attempt, exc)
        raise RuntimeError("TTS 降级链全部失败：" + "; ".join(errors[-4:]))
