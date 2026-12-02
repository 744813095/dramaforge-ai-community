"""OpenAI 兼容 Provider — 支持所有兼容接口（OpenAI/智谱/中转等）"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator, Optional
from openai import AsyncOpenAI
from ..base import (
    BaseAIProvider,
    AIProviderConfig,
    append_negative_prompt_fallback,
    merge_negative_prompts,
)


IMAGE_REFERENCE_REQUEST_TIMEOUT_SECONDS = 90.0
logger = logging.getLogger(__name__)


class OpenAICompatProvider(BaseAIProvider):
    """OpenAI 兼容接口 Provider"""

    def __init__(self, config: AIProviderConfig):
        super().__init__(config)
        self.client = AsyncOpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
        )

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> str:
        content, _ = await self._complete_text(system_prompt, user_prompt, temperature, max_tokens)
        return content

    async def generate_storyboard_text(self, **kwargs):
        # MiniMax M3 supports the thinking switch. Other models retain their own generate_text adapters.
        if self.config.provider != "minimax" or (self.config.model or "").lower() != "minimax-m3":
            return await self.generate_text(**kwargs), ""
        return await self._complete_text(**kwargs, direct_answer=True)

    async def generate_text_direct_answer(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 8192,
    ) -> str:
        """要严格产出 JSON 的正式调用（编辑评审/定向改写）。

        思考型模型（MiniMax-M3）会先把 max_tokens 全烧在推理上，正文留空并
        返回 finish_reason=length，导致调用方只能拿到空串。这类模型必须关掉
        thinking 才能把预算留给正文；其余 provider 保持原样。
        """
        if self.config.provider == "minimax" and (self.config.model or "").lower().startswith("minimax-m3"):
            content, _ = await self._complete_text(
                system_prompt, user_prompt, temperature, max_tokens, direct_answer=True
            )
            return content
        return await self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def _complete_text(self, system_prompt, user_prompt, temperature, max_tokens, *, direct_answer=False):
        response = await self.client.chat.completions.create(
            model=self.config.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
            max_tokens=max_tokens,
            **({"extra_body": {"thinking": {"type": "disabled"}}} if direct_answer else {}),
        )
        choice = response.choices[0]
        content = choice.message.content or ""
        finish = getattr(choice, "finish_reason", None)
        usage = getattr(response, "usage", None)
        logger.log(
            logging.WARNING if finish == "length" or not content else logging.INFO,
            "文本生成 model=%s finish=%s completion_tokens=%s limit=%s chars=%s",
            self.config.model, finish, getattr(usage, "completion_tokens", None), max_tokens, len(content),
        )
        finish = finish if finish in {"stop", "length", "content_filter", "tool_calls"} else "未知"
        tokens = getattr(usage, "completion_tokens", None)
        return content, f"finish_reason={finish}，完成 token {tokens if type(tokens) is int else '未知'}/{max_tokens}，正文字数 {len(content)}"

    async def generate_text_stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> AsyncIterator[str]:
        stream = await self.client.chat.completions.create(
            model=self.config.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024x1024",
        n: int = 1,
        reference_images: Optional[list[str]] = None,
        negative_prompt: Optional[str] = None,
    ) -> list[str]:
        merged_negative = merge_negative_prompts(
            negative_prompt, (self.config.extra_params or {}).get("negative_prompt")
        )
        effective_prompt = append_negative_prompt_fallback(prompt, merged_negative)
        # 图生图模式：有参考图时优先 extra_body.image；部分网关只认顶层 image。
        if reference_images:
            import httpx

            url = f"{self.config.base_url.rstrip('/')}/images/generations"
            headers = {
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
            }
            from .video_provider import _remote_image_input
            refs = [_remote_image_input(ref) if ref.startswith("/storage/") else ref for ref in reference_images]
            model = self.config.model or "agnes-image-2.1-flash"
            # Agnes rejects top-level response_format; keep it inside extra_body.
            # Its img2img endpoint is reliable on 768x1024 but may indefinitely
            # wait for a tall 9:16 canvas, so try the compatible canvas first.
            if size == "1344x768":
                sizes = [size]
            elif self.config.provider == "agnes" and size != "768x1024":
                sizes = ["768x1024", size]
            else:
                sizes = [size]
                if size != "768x1024":
                    sizes.append("768x1024")
            payloads: list[dict] = []
            for sz in sizes:
                extra_body = {"image": refs, "response_format": "url"}
                payloads.append(
                    {
                        "model": model,
                        "prompt": effective_prompt,
                        "size": sz,
                        "extra_body": extra_body,
                    }
                )
                extra_body = {"response_format": "url"}
                payloads.append(
                    {
                        "model": model,
                        "prompt": effective_prompt,
                        "size": sz,
                        "image": refs[0] if len(refs) == 1 else refs,
                        "extra_body": extra_body,
                    }
                )
            last_exc = None
            async with httpx.AsyncClient(timeout=120.0) as client:
                for payload in payloads:
                    try:
                        resp = await asyncio.wait_for(
                            client.post(url, headers=headers, json=payload),
                            timeout=IMAGE_REFERENCE_REQUEST_TIMEOUT_SECONDS,
                        )
                        if resp.status_code >= 400:
                            detail = (resp.text or "")[:300]
                            last_exc = httpx.HTTPStatusError(
                                f"{resp.status_code} for {url}: {detail}",
                                request=resp.request,
                                response=resp,
                            )
                            continue
                        result = resp.json()
                        return [item["url"] for item in result.get("data", [])]
                    except Exception as exc:  # noqa: BLE001 — try next payload shape
                        last_exc = exc
                        continue
            if last_exc is not None:
                raise last_exc
            return []

        # 文生图模式：走 OpenAI 兼容接口
        request = {
            "model": self.config.model or "dall-e-3",
            "prompt": effective_prompt,
            "size": size,
            "n": n,
        }
        response = await self.client.images.generate(**request)
        return [item.url for item in response.data]

    async def synthesize_speech(
        self,
        text: str,
        output_path: str,
        voice: str | None = None,
        style_prompt: str | None = None,
    ) -> str:
        response = await self.client.audio.speech.create(
            model=self.config.model or "tts-1",
            voice=voice or (self.config.extra_params or {}).get("voice") or "alloy",
            input=text,
        )
        response.write_to_file(output_path)
        return output_path

    def plan_image_request(self, *, profile, prompt, refs, size="1024x1024"):
        """Profile-driven image payload plan (no network).

        ``refs`` is the ordered resolved reference list
        ``[{"value", "kind", "required"}]`` with values already normalized to the
        exact URL / data URI the wire will carry. Reference count (Z), single
        item (Y) and full body (X) limits come only from the verified profile.
        """
        from ...services.media_payload import plan_media_payload

        model = self.config.model or "agnes-image-2.1-flash"

        def build_payload(values: list[str]) -> dict:
            payload: dict = {"model": model, "prompt": prompt, "size": size}
            if values:
                payload["extra_body"] = {
                    "image": list(values),
                    "response_format": "url",
                }
            return payload

        return plan_media_payload(
            profile, prompt=prompt, refs=refs, build_payload=build_payload
        )

    async def send_image_request(
        self, *, profile, prompt, refs, size="1024x1024", client=None
    ):
        """Submit the profile-planned image request sending the exact wire bytes."""
        import httpx

        prepared = self.plan_image_request(
            profile=profile, prompt=prompt, refs=refs, size=size
        )
        url = f"{self.config.base_url.rstrip('/')}/images/generations"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        owns_client = client is None
        if owns_client:
            client = httpx.AsyncClient(timeout=120.0)
        try:
            # content=prepared.wire keeps the transmitted bytes byte-for-byte
            # identical to the planned/counted bytes.
            resp = await client.post(url, headers=headers, content=prepared.wire)
            resp.raise_for_status()
            result = resp.json()
        finally:
            if owns_client:
                await client.aclose()
        urls = [item["url"] for item in result.get("data", [])]
        return {"prepared": prepared, "urls": urls, "response": result}
