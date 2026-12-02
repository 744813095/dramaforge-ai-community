"""Xiaomi MiMo Provider."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import AsyncIterator

import httpx

from ..base import AIProviderConfig
from .openai_compat import OpenAICompatProvider


class XiaomiMiMoProvider(OpenAICompatProvider):
    """Xiaomi MiMo OpenAI-compatible provider with TTS support."""

    def __init__(self, config: AIProviderConfig):
        super().__init__(config)
        self.base_url = config.base_url.rstrip("/")
        self._client = httpx.AsyncClient(timeout=300.0)

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "api-key": self.config.api_key,
            "Authorization": f"Bearer {self.config.api_key}",
        }

    def _message_text(self, message: dict, choice: dict) -> str:
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    parts.append(str(item.get("text") or item.get("content") or ""))
            text = "\n".join(part for part in parts if part)
            if text:
                return text

        for key in ("text", "output_text"):
            value = message.get(key) or choice.get(key)
            if isinstance(value, str) and value.strip():
                return value
        if choice.get("finish_reason") == "length" and message.get("reasoning_content"):
            raise RuntimeError(
                "小米 MiMo 输出被截断，未返回最终内容，请提高 max_completion_tokens"
            )
        return ""

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> str:
        effective_max_tokens = max(4096, min(max_tokens * 2, 12000))
        payload = {
            "model": self.config.model or "mimo-v2.5-pro",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_completion_tokens": effective_max_tokens,
            "stream": False,
        }
        resp = await self._client.post(
            f"{self.base_url}/chat/completions",
            headers=self._headers(),
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        choice = data.get("choices", [{}])[0]
        message = choice.get("message", {}) or {}
        return self._message_text(message, choice)

    async def generate_text_stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> AsyncIterator[str]:
        text = await self.generate_text(
            system_prompt, user_prompt, temperature, max_tokens
        )
        if text:
            yield text

    async def synthesize_speech(
        self,
        text: str,
        output_path: str,
        voice: str | None = None,
        style_prompt: str | None = None,
    ) -> str:
        params = self.config.extra_params or {}
        audio_format = params.get("format") or "wav"
        base_model = self.config.model or "mimo-v2.5-tts"

        # 当传入音色描述(style_prompt)时，自动改用「音色设计」模型：
        # 由文字描述驱动音色（含性别/年龄/气质），并且不传 audio.voice。
        use_design = bool(style_prompt)
        if use_design and not base_model.endswith("voicedesign"):
            model = (
                base_model + "-voicedesign"
                if base_model.endswith("-tts")
                else "mimo-v2.5-tts-voicedesign"
            )
        else:
            model = base_model

        voice_id = voice or params.get("voice") or "mimo_default"
        prompt = (
            style_prompt
            or params.get("style_prompt")
            or "自然、清晰、适合竖屏短剧对白，情绪表达贴合台词。"
        )
        audio_params: dict = {"format": audio_format}
        if not use_design:
            # 音色设计模型不接受 audio.voice 字段（会 400）；仅预置音色模型需要。
            audio_params["voice"] = voice_id
        payload = {
            "model": model,
            "messages": [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": text},
            ],
            "audio": audio_params,
        }
        for attempt in range(3):
            resp = await self._client.post(
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
            )
            if resp.status_code == 502 and attempt < 2:
                await asyncio.sleep(1.0)
                continue
            if (
                resp.status_code == 400
                and attempt < 2
                and "Unknown voice" in resp.text
                and audio_params.get("voice") != "mimo_default"
            ):
                # 传入的 voice 不在小米预置音色列表时，回退默认音色重试。
                audio_params["voice"] = "mimo_default"
                continue
            resp.raise_for_status()
            break
        data = resp.json()

        message = data.get("choices", [{}])[0].get("message", {})
        audio = message.get("audio") or {}
        audio_data = audio.get("data")
        if not audio_data:
            raise RuntimeError(
                f"小米 TTS 未返回音频数据: {json.dumps(data, ensure_ascii=False)[:500]}"
            )

        with open(output_path, "wb") as f:
            f.write(base64.b64decode(audio_data))
        return output_path
