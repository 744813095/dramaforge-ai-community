"""Qwen (Token Plan 个人版) Provider — 阿里云百炼千问系列.

适用场景：千问 AI 平台 Token Plan 个人版 / 团队版（统一域名，无需 workspace_id）。
也兼容阿里云百炼按量付费（需要带 workspace_id 的 base_url）。

支持能力：
- 文本生成（OpenAI 兼容 /chat/completions）
- 文生图 / 图编辑（multimodal-generation 同步接口）
- 文生视频（video-synthesis 异步接口 + 轮询）

URL 模板：
- Token Plan 统一域：https://token-plan.cn-beijing.maas.aliyuncs.com
- 百炼按量付费：    https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com

通过 base_url 自动判断走哪条路径：包含 "token-plan" → 统一域，否则按量付费。
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncIterator, Optional

import httpx

from ..base import AIProviderConfig, BaseAIProvider, merge_negative_prompts
from .openai_compat import OpenAICompatProvider


# ───────────────────────── 工具函数 ─────────────────────────

def _is_token_plan(base_url: str) -> bool:
    """判断是否走 Token Plan 统一域（无需 workspace_id）。"""
    return "token-plan" in (base_url or "")


def _extract_image_url(content: list[dict]) -> Optional[str]:
    """从 multimodal-generation 接口的 content 数组里提取 image URL。"""
    for item in content or []:
        if not isinstance(item, dict):
            continue
        img = item.get("image")
        if isinstance(img, str) and img:
            return img
    return None


# ───────────────────────── 文本 Provider（OpenAI 兼容） ─────────────────────────

class QwenTextProvider(OpenAICompatProvider):
    """千问文本生成 — 走百炼 / Token Plan 兼容模式 OpenAI 协议。

    base_url 推荐配置（任选其一）：
    - Token Plan 个人版：https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
    - 百炼按量付费：    https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
    - 通用 dashscope：  https://dashscope.aliyuncs.com/compatible-mode/v1

    支持模型：qwen3.7-max、qwen3.6-flash、qwen-plus、qwen3.8-max-preview、glm-5.2、deepseek-v4-pro 等。
    """

    def __init__(self, config: AIProviderConfig):
        super().__init__(config)
        bu = (config.base_url or "").rstrip("/")
        # 兼容 mode 兜底
        if bu and "compatible-mode" not in bu:
            # 保留 /v1 结尾的兼容（用户可能直接写了 chat/completions 的根）
            if not bu.endswith("/v1") and not bu.endswith("/v3"):
                bu = bu + "/compatible-mode/v1"
            else:
                # 已经是 /v1，插入 compatible-mode
                bu = bu.replace("/v1", "/compatible-mode/v1") if "/compatible-mode" not in bu else bu
            self.config.base_url = bu
        elif not bu:
            # 默认 Token Plan 统一域（北京）
            self.config.base_url = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        self._client = httpx.AsyncClient(timeout=300.0)


# ───────────────────────── 图像 Provider（同步 multimodal-generation） ─────────────────────────

class QwenImageProvider(BaseAIProvider):
    """千问文生图 / 图编辑 Provider — multimodal-generation 同步接口。

    base_url（任选其一）：
    - Token Plan：https://token-plan.cn-beijing.maas.aliyuncs.com
    - 百炼按量：  https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com

    支持模型：qwen-image-2.0-pro、qwen-image-plus、qwen-image-max、wan2.7-image、z-image-turbo 等。

    文生图：
        generate_image(prompt="...") → ["https://..."]

    接力图生图（角色一致性关键）：
        generate_image(prompt="...", reference_images=["https://上一镜url"]) → ["https://..."]
    """

    GENERATION_PATH = "/api/v1/services/aigc/multimodal-generation/generation"

    def __init__(self, config: AIProviderConfig):
        super().__init__(config)
        bu = (config.base_url or "").rstrip("/")
        if not bu:
            bu = "https://token-plan.cn-beijing.maas.aliyuncs.com"
        self.base_url = bu
        self.model = config.model or "qwen-image-2.0-pro"
        self._client = httpx.AsyncClient(timeout=300.0)

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

    async def generate_text(self, *args, **kwargs) -> str:  # type: ignore[override]
        raise NotImplementedError("QwenImageProvider 不支持文本生成，请用 QwenTextProvider")

    async def generate_text_stream(self, *args, **kwargs) -> AsyncIterator[str]:  # type: ignore[override]
        raise NotImplementedError("QwenImageProvider 不支持文本生成")
        yield ""  # noqa

    async def synthesize_speech(self, *args, **kwargs) -> str:  # type: ignore[override]
        raise NotImplementedError("QwenImageProvider 不支持 TTS")

    async def generate_video(self, *args, **kwargs) -> dict:  # type: ignore[override]
        raise NotImplementedError("QwenImageProvider 不支持视频，请用 QwenVideoProvider")

    async def check_video_task(self, *args, **kwargs) -> dict:  # type: ignore[override]
        raise NotImplementedError("QwenImageProvider 不支持视频任务")

    # ── 核心生图 ──

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024*1024",
        n: int = 1,
        reference_images: Optional[list[str]] = None,
        negative_prompt: Optional[str] = None,
    ) -> list[str]:
        """同步文生图 / 图编辑。

        size 形如 "1024*1024"（用 * 不是 x）。如果传 "1024x1024" 会自动转。
        """
        # 兼容 DramaForge 其他 provider 的 "1024x1024" 写法
        qwen_size = size.replace("x", "*") if "x" in size and "*" not in size else size

        # 构造 messages.content：有参考图时先图后文，无参考图时只有 text
        if reference_images:
            content: list[dict] = []
            for ref in reference_images[:4]:  # qwen-image-2.0-pro 最多 4 张
                content.append({"image": ref})
            content.append({"text": prompt})
        else:
            content = [{"text": prompt}]

        payload: dict[str, Any] = {
            "model": self.model,
            "input": {
                "messages": [
                    {"role": "user", "content": content}
                ]
            },
            "parameters": {
                "size": qwen_size,
                "n": max(1, min(n, 6)),  # qwen-image-2.0-pro 支持 1-6 张
            },
        }

        # Request terms lead configured defaults; repeated terms are sent once.
        ep = self.config.extra_params or {}
        merged_negative = merge_negative_prompts(
            negative_prompt, ep.get("negative_prompt")
        )
        if merged_negative:
            payload["parameters"]["negative_prompt"] = merged_negative
        if ep.get("seed") is not None:
            payload["parameters"]["seed"] = int(ep["seed"])

        resp = await self._client.post(
            f"{self.base_url}{self.GENERATION_PATH}",
            headers=self._headers(),
            json=payload,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"千问文生图 HTTP {resp.status_code}: {resp.text[:500]}"
            )
        data = resp.json()
        choices = (data.get("output") or {}).get("choices") or []
        urls: list[str] = []
        for choice in choices:
            message = choice.get("message") or {}
            content_list = message.get("content") or []
            url = _extract_image_url(content_list)
            if url:
                urls.append(url)
        if not urls:
            raise RuntimeError(
                f"千问文生图未返回 image URL: {json.dumps(data, ensure_ascii=False)[:500]}"
            )
        return urls


# ───────────────────────── 视频 Provider（异步 + 轮询） ─────────────────────────

class QwenVideoProvider(BaseAIProvider):
    """千问文生视频 Provider — video-synthesis 异步接口。

    base_url 同 QwenImageProvider。

    支持模型：wan2.7-t2v、wan2.5-t2v、happyhorse-1.1-t2v 等。

    工作流：
        1. submit → task_id
        2. 轮询 GET /api/v1/tasks/{task_id}
        3. SUCCEEDED → output.video_url
    """

    SUBMIT_PATH = "/api/v1/services/aigc/video-generation/video-synthesis"
    TASK_PATH_TEMPLATE = "/api/v1/tasks/{task_id}"

    def __init__(self, config: AIProviderConfig):
        super().__init__(config)
        bu = (config.base_url or "").rstrip("/")
        if not bu:
            bu = "https://token-plan.cn-beijing.maas.aliyuncs.com"
        self.base_url = bu
        self.model = config.model or "wan2.7-t2v"
        self._client = httpx.AsyncClient(timeout=120.0)

    def _headers(self, async_mode: bool = True) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        if async_mode:
            h["X-DashScope-Async"] = "enable"
        return h

    async def generate_text(self, *args, **kwargs) -> str:  # type: ignore[override]
        raise NotImplementedError("QwenVideoProvider 不支持文本生成")

    async def generate_text_stream(self, *args, **kwargs) -> AsyncIterator[str]:  # type: ignore[override]
        raise NotImplementedError("QwenVideoProvider 不支持文本生成")
        yield ""  # noqa

    async def synthesize_speech(self, *args, **kwargs) -> str:  # type: ignore[override]
        raise NotImplementedError("QwenVideoProvider 不支持 TTS")

    async def generate_image(self, *args, **kwargs) -> list[str]:  # type: ignore[override]
        raise NotImplementedError("QwenVideoProvider 不支持图片，请用 QwenImageProvider")

    # ── 视频核心 ──

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        """提交视频任务，返回 {task_id, status='pending'}。"""
        if image_url:
            payload: dict[str, Any] = {
                "model": self.model,
                "input": {
                    "prompt": prompt,
                    "img_url": image_url,
                },
                "parameters": {},
            }
        else:
            payload = {
                "model": self.model,
                "input": {"prompt": prompt},
                "parameters": {},
            }

        # 透传常用参数
        ep = self.config.extra_params or {}
        params = payload["parameters"]
        if ep.get("duration"):
            params["duration"] = int(ep["duration"])  # 2-15 秒
        if ep.get("resolution"):
            params["resolution"] = ep["resolution"]  # 720P / 1080P
        if ep.get("ratio"):
            params["ratio"] = ep["ratio"]  # 16:9 / 9:16 / 1:1
        if ep.get("negative_prompt"):
            payload["input"]["negative_prompt"] = ep["negative_prompt"]

        resp = await self._client.post(
            f"{self.base_url}{self.SUBMIT_PATH}",
            headers=self._headers(async_mode=True),
            json=payload,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"千问视频提交 HTTP {resp.status_code}: {resp.text[:500]}"
            )
        data = resp.json()
        output = data.get("output") or {}
        task_id = output.get("task_id")
        if not task_id:
            raise RuntimeError(
                f"千问视频未返回 task_id: {json.dumps(data, ensure_ascii=False)[:500]}"
            )
        return {
            "task_id": task_id,
            "status": "pending",
            "raw": data,
        }

    async def check_video_task(self, task_id: str) -> dict:
        """查询视频任务状态。

        返回 {status, video_url, progress, raw}
        status: pending | running | succeeded | failed
        """
        resp = await self._client.get(
            f"{self.base_url}{self.TASK_PATH_TEMPLATE.format(task_id=task_id)}",
            headers=self._headers(async_mode=False),
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"千问视频查询 HTTP {resp.status_code}: {resp.text[:500]}"
            )
        data = resp.json()
        output = data.get("output") or {}
        raw_status = str(output.get("task_status") or "").upper()

        status_map = {
            "PENDING": "pending",
            "RUNNING": "running",
            "SUCCEEDED": "succeeded",
            "FAILED": "failed",
            "CANCELED": "failed",
            "UNKNOWN": "failed",
        }
        status = status_map.get(raw_status, "pending")
        video_url = output.get("video_url") if status == "succeeded" else None
        progress = int(output.get("progress") or (100 if status == "succeeded" else 0))

        return {
            "status": status,
            "video_url": video_url,
            "progress": progress,
            "raw": data,
        }

    async def wait_for_video(
        self,
        task_id: str,
        *,
        max_wait: int = 900,
        poll_interval: int = 8,
    ) -> dict:
        """轮询直到完成或超时。返回 check_video_task 的结果。"""
        waited = 0
        while waited < max_wait:
            result = await self.check_video_task(task_id)
            if result["status"] in ("succeeded", "failed"):
                return result
            await asyncio.sleep(poll_interval)
            waited += poll_interval
        return {
            "status": "timeout",
            "video_url": None,
            "progress": 0,
            "raw": {"reason": f"轮询超时 {max_wait}s"},
        }
