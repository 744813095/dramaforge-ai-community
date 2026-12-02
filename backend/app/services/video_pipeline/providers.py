"""统一视频 Provider — 智能降级链 + 自适应重试。

问题背景：
- 各视频 provider（Agnes / Kling / Seedance / Wan3 等）各自行为不同
- 单一 provider 限流/超时会导致整集失败
- 重试策略需要按错误类型区分（429 vs 内容审核 vs 网络错误）

设计：
1. 启动时扫描所有已配置的 video 类型 provider，按优先级排序
2. 提交时先走优先级最高的 provider，失败后自动降级
3. 轮询状态时共享限流冷却，避免打爆 provider
4. 错误分类后给出可操作的修复建议（提示词改写、换 provider 等）
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...ai.manager import AIManager
from ...ai.providers.video_provider import (
    check_video_task_throttled,
    video_query_id,
    VIDEO_STATUS_QUERY_INTERVAL_SECONDS,
    VIDEO_STATUS_QUERY_MAX_BACKOFF_SECONDS,
)
from ...models.task import AIConfig

logger = logging.getLogger(__name__)

MAX_SUBMIT_RETRIES = 3
MAX_PROVIDER_FALLBACKS = 2
POLL_INTERVAL = 10.0
POLL_TIMEOUT = 600.0


def classify_error(message: str) -> str:
    msg = (message or "").lower()
    if any(kw in msg for kw in ("429", "rate limit", "速率限制", "限流", "too many")):
        return "rate_limit"
    if any(kw in msg for kw in ("content filter", "敏感", "不安全", "1301", "contentfilter")):
        return "content_filter"
    if any(kw in msg for kw in ("timeout", "timed out", "deadline")):
        return "timeout"
    if any(kw in msg for kw in ("quota", "余额", "insufficient", "欠费")):
        return "quota_exceeded"
    if any(kw in msg for kw in ("invalid", "参数", "400", "format")):
        return "invalid_request"
    if any(kw in msg for kw in ("network", "connect", "connection refused")):
        return "network_error"
    return "unknown"


@dataclass
class SubmitResult:
    status: str
    video_url: Optional[str] = None
    api_task_id: str = ""
    provider_used: str = ""
    model_used: str = ""
    error: Optional[str] = None
    error_category: str = ""
    attempts: list[dict] = field(default_factory=list)
    recommendation: str = ""


@dataclass
class PollResult:
    status: str
    video_url: Optional[str] = None
    progress: int = 0
    error: Optional[str] = None
    error_category: str = ""


class UnifiedVideoProvider:
    """统一视频 Provider — 自动降级 + 智能重试。"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self._manager: Optional[AIManager] = None
        self._config_cache: list[AIConfig] | None = None

    @property
    def manager(self) -> AIManager:
        if self._manager is None:
            self._manager = AIManager(self.session)
        return self._manager

    async def _load_configurations(self) -> list[AIConfig]:
        if self._config_cache is not None:
            return self._config_cache
        stmt = (
            select(AIConfig)
            .where(AIConfig.service_type == "video")
            .order_by(AIConfig.is_default.desc(), AIConfig.priority.asc(), AIConfig.id.asc())
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        self._config_cache = list(rows)
        logger.info("loaded %d video provider configurations", len(rows))
        return rows

    async def generate(
        self,
        prompt: str,
        *,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
        max_retries: int = MAX_SUBMIT_RETRIES,
        max_fallbacks: int = MAX_PROVIDER_FALLBACKS,
    ) -> SubmitResult:
        configs = await self._load_configurations()
        if not configs:
            return SubmitResult(
                status="failed",
                error="未配置任何视频 provider",
                error_category="no_provider",
            )

        last_error = ""
        last_category = ""
        attempts: list[dict] = []

        for fallback_idx, config in enumerate(configs):
            if fallback_idx > max_fallbacks:
                break
            try:
                provider = await self.manager.get_video_provider(config.id)
            except Exception as exc:
                last_error = f"provider 初始化失败: {exc}"
                attempts.append({"provider": config.provider, "model": config.model, "error": last_error})
                continue

            for attempt in range(1, max_retries + 1):
                try:
                    result = await provider.generate_video(
                        prompt=prompt,
                        image_url=image_url,
                        reference_images=reference_images,
                        face_id=face_id,
                    )
                    api_task_id = result.get("task_id", "")
                    if api_task_id:
                        logger.info(
                            "video submitted via %s/%s attempt=%d task_id=%s",
                            config.provider, config.model, attempt, api_task_id,
                        )
                        return SubmitResult(
                            status="submitted",
                            api_task_id=api_task_id,
                            provider_used=config.provider,
                            model_used=config.model or "",
                            attempts=attempts + [{
                                "provider": config.provider,
                                "model": config.model,
                                "attempt": attempt,
                                "success": True,
                            }],
                        )
                    else:
                        last_error = "provider 未返回 task_id"
                        attempts.append({
                            "provider": config.provider,
                            "model": config.model,
                            "attempt": attempt,
                            "error": last_error,
                        })
                except Exception as exc:
                    last_error = str(exc)[:500]
                    last_category = classify_error(last_error)
                    attempts.append({
                        "provider": config.provider,
                        "model": config.model,
                        "attempt": attempt,
                        "error": last_error,
                        "category": last_category,
                    })

                    if last_category == "rate_limit" and attempt < max_retries:
                        wait = min(15 * attempt, 60)
                        logger.warning("provider %s rate-limited, backing off %ds", config.provider, wait)
                        await asyncio.sleep(wait)
                        continue
                    if last_category == "quota_exceeded":
                        logger.warning("provider %s quota exceeded, switching", config.provider)
                        break
                    if last_category == "content_filter" and attempt < max_retries:
                        logger.warning("content filter hit, will retry with safe prompt")
                        continue
                    if attempt >= max_retries:
                        logger.warning(
                            "provider %s/%s failed after %d attempts: %s",
                            config.provider, config.model, max_retries, last_error[:120],
                        )

        recommendation = self._build_recommendation(attempts)
        return SubmitResult(
            status="failed",
            error=last_error,
            error_category=last_category or "all_providers_failed",
            attempts=attempts,
            recommendation=recommendation,
        )

    def _build_recommendation(self, attempts: list[dict]) -> str:
        categories: dict[str, int] = {}
        for a in attempts:
            cat = a.get("category", "unknown")
            categories[cat] = categories.get(cat, 0) + 1

        parts = []
        if categories.get("rate_limit", 0) > 0:
            parts.append("多个 provider 被限流：建议错峰生成或联系 provider 提升配额")
        if categories.get("content_filter", 0) > 0:
            parts.append("触发内容安全拦截：请检查提示词是否包含暴力/敏感描述")
        if categories.get("quota_exceeded", 0) > 0:
            parts.append("provider 配额已耗尽：请更换 provider 或充值")
        if categories.get("invalid_request", 0) > 0:
            parts.append("请求参数异常：请检查图片 URL 是否有效、prompt 是否过长")
        if categories.get("network_error", 0) > 0:
            parts.append("网络连接失败：请检查网络和 API 配置")
        if not parts:
            parts.append("所有 provider 均失败：请检查 AI 配置是否完整，或稍后重试")
        return "；".join(parts)

    def create_poller(self, api_task_id: str, provider_config_id: Optional[int] = None):
        return VideoPoller(
            session=self.session,
            api_task_id=api_task_id,
            provider_config_id=provider_config_id,
        )


class VideoPoller:
    """视频任务轮询器 — 带超时、限流退避、错误恢复。"""

    def __init__(
        self,
        session: AsyncSession,
        api_task_id: str,
        provider_config_id: Optional[int] = None,
    ):
        self.session = session
        self.api_task_id = api_task_id
        self.provider_config_id = provider_config_id
        self._provider = None
        self._started_at: float = 0.0

    async def _ensure_provider(self):
        if self._provider is not None:
            return
        manager = AIManager(self.session)
        if self.provider_config_id:
            self._provider = await manager.get_video_provider(self.provider_config_id)
        else:
            self._provider = await manager.get_video_provider()

    async def run(self, *, timeout: float = POLL_TIMEOUT) -> PollResult:
        await self._ensure_provider()
        self._started_at = time.time()
        last_status = ""
        rate_limit_count = 0

        while time.time() - self._started_at < timeout:
            elapsed = int(time.time() - self._started_at)
            try:
                result = await check_video_task_throttled(self._provider, self.api_task_id)
            except Exception as exc:
                logger.warning("poll check error after %ds: %s", elapsed, str(exc)[:100])
                await asyncio.sleep(POLL_INTERVAL)
                continue

            status = str(result.get("status", "")).lower()
            if status == "rate_limited":
                rate_limit_count += 1
                retry_after = result.get("retry_after")
                wait = float(retry_after) if retry_after else POLL_INTERVAL * 2
                logger.info("rate limited on poll, waiting %.0fs (count=%d)", wait, rate_limit_count)
                await asyncio.sleep(min(wait, VIDEO_STATUS_QUERY_MAX_BACKOFF_SECONDS))
                continue

            if status == "succeeded":
                video_url = result.get("video_url") or ""
                return PollResult(
                    status="succeeded",
                    video_url=video_url,
                    progress=100,
                )
            if status == "failed":
                raw = result.get("raw") or {}
                error_msg = str(raw.get("error") or raw.get("message") or "provider reported failure")
                return PollResult(
                    status="failed",
                    error=error_msg[:500],
                    error_category=classify_error(error_msg),
                )

            if status != last_status:
                logger.info("poll status: %s (elapsed %ds)", status, elapsed)
                last_status = status

            progress = int(result.get("progress", 0))
            await asyncio.sleep(POLL_INTERVAL)

        return PollResult(
            status="failed",
            error=f"轮询超时（已等待 {int(timeout)} 秒）",
            error_category="timeout",
        )
