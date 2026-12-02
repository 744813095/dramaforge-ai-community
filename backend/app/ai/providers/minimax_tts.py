"""MiniMax TTS Provider — 使用 MiniMax T2A V2 API 进行语音合成."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import AsyncIterator

import httpx

from ..base import BaseAIProvider, AIProviderConfig


# MiniMax 预置音色列表
MINIMAX_VOICES = [
    {"id": "male-qn-qingse", "name": "男声-青年-青涩"},
    {"id": "male-qn-bada", "name": "男声-青年-霸道"},
    {"id": "male-qn-wenrou", "name": "男声-青年-温柔"},
    {"id": "male-qn-yujie", "name": "男声-青年-郁结"},
    {"id": "male-ql-zexi", "name": "男声-老年-泽溪"},
    {"id": "female-yujie", "name": "女声-御姐"},
    {"id": "female-shaonv", "name": "女声-少女"},
    {"id": "female-ss-youyou", "name": "女声-少儿-悠悠"},
    {"id": "female-bohe", "name": "女声-薄荷"},
    {"id": "female-ql-wuxin", "name": "女声-老年-无心"},
    {"id": "female-ql-aiyu", "name": "女声-老年-爱雨"},
    {"id": "female-tianmei", "name": "女声-甜美"},
    {"id": "presenter_female", "name": "女声-主持人"},
    {"id": "presenter_male", "name": "男声-主持人"},
    {"id": "audiobook_female", "name": "女声-有声书"},
    {"id": "audiobook_male", "name": "男声-有声书"},
    {"id": "English_expressive_narrator", "name": "英语-表现力叙述者"},
]

MINIMAX_TTS_MODELS = [
    {"id": "speech-2.8-hd", "name": "speech-2.8-hd (最新高清语音)"},
    {"id": "speech-2.6-hd", "name": "speech-2.6-hd (高清语音)"},
    {"id": "speech-2.6-turbo", "name": "speech-2.6-turbo (快速合成)"},
]


class MiniMaxTTSProvider(BaseAIProvider):
    """MiniMax TTS 语音合成 Provider (T2A V2 API)"""

    def __init__(self, config: AIProviderConfig):
        super().__init__(config)
        self.base_url = config.base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> str:
        raise NotImplementedError("MiniMax TTS Provider 不支持文本生成")

    async def generate_text_stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> AsyncIterator[str]:
        raise NotImplementedError("MiniMax TTS Provider 不支持文本生成")

    async def synthesize_speech(
        self,
        text: str,
        output_path: str,
        voice: str | None = None,
        style_prompt: str | None = None,
    ) -> str:
        params = self.config.extra_params or {}
        model = self.config.model or "speech-2.8-hd"
        voice_id = voice or params.get("voice") or "male-qn-qingse"
        audio_format = params.get("format") or "mp3"
        sample_rate = params.get("sample_rate") or 32000

        payload = {
            "model": model,
            "text": text,
            "stream": False,
            "voice_setting": {
                "voice_id": voice_id,
                "speed": params.get("speed", 1.0),
                "vol": params.get("vol", 1.0),
                "pitch": params.get("pitch", 0),
            },
            "audio_setting": {
                "sample_rate": sample_rate,
                "format": audio_format,
                "channel": 1,
            },
        }

        # 额外参数：字幕
        if params.get("subtitle_enable"):
            payload["subtitle_enable"] = True

        async with httpx.AsyncClient(timeout=300.0) as client:
            # 注意：DB 里的 MiniMax 配置 base_url 通常是 `https://api.minimaxi.com/v1`
            # （OpenAI 兼容通道要带 /v1），但 T2A 端点是 `{host}/v1/t2a_v2` ——
            # 直接拼会变成 /v1/v1/t2a_v2 打 404。这里统一归一化。
            base = self.base_url.rstrip("/")
            if base.endswith("/v1"):
                base = base[: -len("/v1")]
            resp = await client.post(
                f"{base}/v1/t2a_v2",
                headers=self._headers(),
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        base_resp = data.get("base_resp", {})
        if base_resp.get("status_code", 0) != 0:
            raise RuntimeError(
                f"MiniMax TTS 合成失败: {base_resp.get('status_msg', 'unknown')} "
                f"(code={base_resp.get('status_code')})"
            )

        audio_field = (data.get("data") or {}).get("audio")
        if not audio_field:
            raise RuntimeError(
                f"MiniMax TTS 未返回音频数据: {json.dumps(data, ensure_ascii=False)[:500]}"
            )

        await _write_audio_with_target_container(
            _decode_audio_field(audio_field), output_path, audio_format
        )
        return output_path


_AUDIO_MAGICS = (
    b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xf1",
    b"RIFF", b"OggS", b"ftyp", b"fLaC",
)


def _looks_like_audio(data: bytes) -> bool:
    return bool(data) and any(data.startswith(m) for m in _AUDIO_MAGICS)


def _decode_audio_field(value: str) -> bytes:
    """解码 MiniMax 返回的音频字段。

    **踩过的坑（实测 2026-09）**：MiniMax T2A V2 的 `data.audio` 是 **hex 字符串**，
    不是 base64。老实现 `base64.b64decode` 会解出高熵乱码：
      - 字节数看似正常（例：79464 字符 hex → 39732 字节）
      - 头部不是 ID3/RIFF，ffmpeg 直接报 `Failed to find two consecutive MPEG audio frames`
      - 上层 `comic/compose.py` 捕获异常后把该镜标成待修，并且不会把静音成片当成可发布结果

    判断顺序：hex 解出来像音频 → 用 hex；否则 base64 解出来像音频 → 用 base64；
    都不像就按 MiniMax 官方口径回落到 hex。**按内容判断，不按文档猜。**
    """
    s = value.strip()
    raw_hex: bytes | None = None
    if s and len(s) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in s):
        try:
            raw_hex = bytes.fromhex(s)
        except ValueError:
            raw_hex = None
        if raw_hex is not None and _looks_like_audio(raw_hex):
            return raw_hex

    try:
        raw_b64 = base64.b64decode(s, validate=False)
    except Exception:  # noqa: BLE001
        raw_b64 = b""
    if _looks_like_audio(raw_b64):
        return raw_b64

    return raw_hex if raw_hex is not None else raw_b64


async def _write_audio_with_target_container(
    raw: bytes,
    output_path: str,
    source_format: str,
) -> None:
    """把上游音频写进调用方要的容器。

    为什么必须转：上游按 `audio_setting.format` 返回**裸 mp3 数据**，而调用方
    （如 `comic/compose.py`）要的是 `voice_N.m4a`。只改后缀会让 ffmpeg 直接报
    `moov atom not found` —— 音频流存在、能读字节，但**任何解码都失败**，
    上层会把整条 TTS 判为失败并降级为静音（实测就是这样丢了 8 条配音）。
    """
    out = Path(output_path)
    want = out.suffix.lstrip(".").lower()
    src = (source_format or "mp3").lstrip(".").lower()

    if not want or want == src:
        out.write_bytes(raw)
        return

    tmp = out.with_name(f"{out.stem}._src.{src}")
    tmp.write_bytes(raw)
    codec = "aac" if want in ("m4a", "mp4", "mov") else src
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-v", "error", "-i", str(tmp),
            "-c:a", codec, "-b:a", "128k", str(out),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            detail = (stderr or b"").decode("utf-8", errors="ignore")[-300:]
            raise RuntimeError(f"TTS 音频转容器失败（{src} → {want}）: {detail}")
    except FileNotFoundError:
        # 没装 ffmpeg：至少保证字节落盘，不静默丢文件
        out.write_bytes(raw)
    finally:
        tmp.unlink(missing_ok=True)
