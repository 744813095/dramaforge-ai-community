"""AIGC2D Next providers for Kling image and video APIs."""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
from pathlib import Path
from typing import Optional

import httpx

from ...config import STORAGE_DIR
from ..base import (
    AIProviderConfig,
    BaseAIProvider,
    append_negative_prompt_fallback,
    merge_negative_prompts,
)


VIDEO_KINDS = {"text2video", "image2video"}
UPSTREAM_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,199}$")
MAX_IMAGE_BYTES = 20 * 1024 * 1024
SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
SUPPORTED_DATA_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _validate_image_bytes(data: bytes, source: str) -> None:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"AIGC2D 参考图片大小超过 20 MiB: {source}")
    is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpeg = data.startswith(b"\xff\xd8\xff")
    is_webp = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if not (is_png or is_jpeg or is_webp):
        raise ValueError(f"AIGC2D 参考图片格式无效，仅支持 PNG/JPEG/WebP: {source}")


def aspect_ratio_for_size(size: str) -> str:
    """Map an arbitrary WxH size to the nearest AIGC2D-supported ratio."""
    try:
        width, height = (float(value) for value in size.lower().split("x", 1))
        ratio = width / height
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        return "9:16"

    choices = {
        "1:1": 1,
        "16:9": 16 / 9,
        "9:16": 9 / 16,
        "4:3": 4 / 3,
        "3:4": 3 / 4,
        "3:2": 3 / 2,
        "2:3": 2 / 3,
        "21:9": 21 / 9,
    }
    return min(choices, key=lambda name: abs(choices[name] - ratio))


def normalize_aigc2d_image_input(value: str) -> str:
    """Return a remote URL or raw base64 accepted by the AIGC2D API."""
    if not value or value.startswith(("http://", "https://")):
        return value
    if value.startswith("data:image/"):
        header, separator, encoded = value.partition(",")
        media_type = header.removeprefix("data:").split(";", 1)[0].lower()
        if (
            not separator
            or ";base64" not in header.lower()
            or media_type not in SUPPORTED_DATA_IMAGE_TYPES
        ):
            raise ValueError("AIGC2D 参考图片 data URI 格式无效")
        compact = "".join(encoded.split())
        if len(compact) * 3 // 4 > MAX_IMAGE_BYTES:
            raise ValueError("AIGC2D 参考图片大小超过 20 MiB: data URI")
        try:
            data = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("AIGC2D 参考图片 data URI 不是有效 base64") from exc
        _validate_image_bytes(data, "data URI")
        return base64.b64encode(data).decode("ascii")

    root = STORAGE_DIR.resolve()
    if value.startswith("/storage/"):
        path = (root / value.removeprefix("/storage/")).resolve()
    else:
        candidate = Path(value).expanduser()
        path = (candidate if candidate.is_absolute() else root / candidate).resolve()

    if path == root or root not in path.parents:
        raise ValueError("AIGC2D 图片路径越出存储目录")

    if not path.is_file():
        raise ValueError(f"AIGC2D 参考图片不存在: {value}")
    if path.suffix.lower() not in SUPPORTED_IMAGE_SUFFIXES:
        raise ValueError(f"AIGC2D 参考图片格式无效: {value}")
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ValueError(f"AIGC2D 参考图片大小超过 20 MiB: {value}")
    data = path.read_bytes()
    _validate_image_bytes(data, value)
    return base64.b64encode(data).decode("ascii")


def _headers(config: AIProviderConfig) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }


def normalize_aigc2d_base_url(value: str) -> str:
    """Return the platform root used by both /v1 and /kling/v1 endpoints."""
    base_url = value.rstrip("/")
    return base_url[:-3] if base_url.endswith("/v1") else base_url


def _base(config: AIProviderConfig) -> str:
    return normalize_aigc2d_base_url(config.base_url)


def _data(payload: dict, operation: str) -> dict:
    if payload.get("code") not in (0, "0"):
        raise RuntimeError(f"AIGC2D {operation}失败: {str(payload)[:600]}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"AIGC2D {operation}未返回 data")
    return data


async def _json(response, operation: str) -> dict:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        hints = {
            401: "API Key 无效或令牌分组不可用",
            404: "Base URL、接口路径或模型名称不匹配",
            429: "请求频率受限",
        }
        hint = hints.get(exc.response.status_code, "上游请求失败")
        raise RuntimeError(
            f"AIGC2D {operation}返回 HTTP {exc.response.status_code}（{hint}）: "
            f"{exc.response.text[:600]}"
        ) from exc

    try:
        payload = response.json()
    except Exception as exc:
        raise RuntimeError(f"AIGC2D {operation}返回无效 JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"AIGC2D {operation}返回无效 JSON 对象")
    return payload


class AIGC2DImageProvider(BaseAIProvider):
    """Kling image generation through AIGC2D's asynchronous endpoints."""

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024x1024",
        n: int = 1,
        reference_images: Optional[list[str]] = None,
        seed: Optional[int] = None,
        negative_prompt: Optional[str] = None,
    ) -> list[str]:
        # The comic face-lock wrapper always supplies a seed when enabled.
        # AIGC2D's documented Kling image payload has no seed field, so accept
        # it for interface compatibility without forwarding an unknown field.
        del seed

        extra_params = self.config.extra_params or {}
        raw_references = list(reference_images or [])
        model = self.config.model or "kling-v2"

        if model in {"kling-image-o1", "kling-v3-omni"}:
            kind = "omni-image"
            selected_references = raw_references
        elif len(raw_references) > 1:
            kind = "multi-image2image"
            selected_references = raw_references[:4]
        else:
            kind = "generations"
            selected_references = raw_references

        references = [
            normalize_aigc2d_image_input(item) for item in selected_references
        ]

        payload = {
            "model_name": model,
            "prompt": prompt,
            "resolution": extra_params.get("resolution", "1k"),
            "n": max(1, min(9, int(n))),
            "aspect_ratio": extra_params.get("aspect_ratio")
            or aspect_ratio_for_size(size),
        }
        if kind == "omni-image" and references:
            payload["image_list"] = [{"image": item} for item in references]
        elif kind == "multi-image2image":
            payload.pop("resolution", None)
            payload["subject_image_list"] = [
                {"subject_image": item} for item in references
            ]
        elif references:
            payload["image"] = references[0]

        merged_negative = merge_negative_prompts(
            negative_prompt, extra_params.get("negative_prompt")
        )
        if merged_negative:
            if kind == "generations":
                payload["negative_prompt"] = merged_negative
            else:
                payload["prompt"] = append_negative_prompt_fallback(
                    prompt, merged_negative
                )

        base_url = _base(self.config)
        headers = _headers(self.config)
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                f"{base_url}/kling/v1/images/{kind}",
                headers=headers,
                json=payload,
            )
            submitted = await _json(response, "图片提交")
            task_id = str(_data(submitted, "图片提交").get("task_id") or "")
            if not task_id:
                raise RuntimeError("AIGC2D 图片提交未返回 task_id")

            loop = asyncio.get_running_loop()
            deadline = loop.time() + float(extra_params.get("poll_timeout", 600))
            query_error_count = 0
            while True:
                query_error = None
                try:
                    response = await client.get(
                        f"{base_url}/kling/v1/images/{kind}/{task_id}",
                        headers=headers,
                    )
                    status_code = getattr(response, "status_code", 200)
                    if status_code in {408, 429} or status_code >= 500:
                        query_error = (
                            f"HTTP {status_code}: "
                            f"{getattr(response, 'text', '')[:600]}"
                        )
                except httpx.RequestError as exc:
                    query_error = f"{type(exc).__name__}: {str(exc)[:600]}"

                if query_error:
                    query_error_count += 1
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise RuntimeError(
                            f"AIGC2D 图片任务 {task_id} 查询失败且等待超时: "
                            f"{query_error}"
                        )
                    retry_base = max(
                        0.0,
                        float(extra_params.get("poll_retry_interval", 2)),
                    )
                    retry_cap = max(
                        retry_base,
                        float(extra_params.get("poll_retry_max_interval", 30)),
                    )
                    retry_delay = min(
                        retry_cap,
                        retry_base * (2 ** min(query_error_count - 1, 4)),
                    )
                    await asyncio.sleep(min(retry_delay, remaining))
                    continue

                status_payload = await _json(response, "图片任务查询")
                query_error_count = 0
                data = _data(status_payload, "图片任务查询")
                status = str(data.get("task_status") or "").lower()

                if status == "succeeded":
                    images = (data.get("task_result") or {}).get("images") or []
                    urls = [
                        str(item["url"])
                        for item in images
                        if isinstance(item, dict) and item.get("url")
                    ]
                    if not urls:
                        raise RuntimeError(
                            "AIGC2D 图片任务成功但未返回图片 URL"
                        )
                    return urls
                if status == "failed":
                    raise RuntimeError(
                        f"AIGC2D 图片任务失败: {str(data)[:600]}"
                    )
                if loop.time() >= deadline:
                    raise TimeoutError(f"AIGC2D 图片任务 {task_id} 等待超时")

                await asyncio.sleep(float(extra_params.get("poll_interval", 3)))

    def plan_image_request(self, *, profile, prompt, refs, size="1024x1024", n=1):
        """Profile-driven image payload plan (no network).

        ``refs`` is the ordered resolved reference list
        ``[{"value", "kind", "required"}]``. Reference values are normalized to
        the exact URL / base64 the wire will carry *before* planning, so the
        counted bytes equal the sent bytes. Z (max reference count) is taken
        only from the verified profile — no silent ``[:4]`` truncation.
        """
        from ...services.media_payload import plan_media_payload

        model = self.config.model or "kling-v2"
        extra_params = self.config.extra_params or {}
        normalized_refs = [
            {**ref, "value": normalize_aigc2d_image_input(ref["value"])}
            for ref in (refs or [])
        ]

        def build_payload(values: list[str]) -> dict:
            payload = {
                "model_name": model,
                "prompt": prompt,
                "n": max(1, min(9, int(n))),
                "aspect_ratio": extra_params.get("aspect_ratio")
                or aspect_ratio_for_size(size),
            }
            if values:
                payload["subject_image_list"] = [
                    {"subject_image": value} for value in values
                ]
            else:
                payload["resolution"] = extra_params.get("resolution", "1k")
            return payload

        return plan_media_payload(
            profile, prompt=prompt, refs=normalized_refs, build_payload=build_payload
        )

    async def send_image_request(
        self, *, profile, prompt, refs, size="1024x1024", n=1, client=None
    ):
        """Submit the profile-planned image request sending the exact wire bytes."""
        prepared = self.plan_image_request(
            profile=profile, prompt=prompt, refs=refs, size=size, n=n
        )
        base_url = _base(self.config)
        url = f"{base_url}/kling/v1/images/multi-image2image"
        headers = {**_headers(self.config)}
        owns_client = client is None
        if owns_client:
            client = httpx.AsyncClient(timeout=120.0)
        try:
            # content=prepared.wire guarantees the transmitted bytes are byte-for
            # byte identical to the planned/counted bytes.
            response = await client.post(url, headers=headers, content=prepared.wire)
            submitted = await _json(response, "图片提交")
        finally:
            if owns_client:
                await client.aclose()
        return {"prepared": prepared, "response": submitted}


class AIGC2DKlingVideoProvider(BaseAIProvider):
    """Kling text/image-to-video tasks through AIGC2D."""

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        del reference_images, face_id

        kind = "image2video" if image_url else "text2video"
        extra_params = self.config.extra_params or {}
        payload = {
            "model_name": self.config.model or "kling-v3",
            "prompt": prompt,
            "mode": extra_params.get("mode", "std"),
            "duration": int(extra_params.get("duration", 5)),
            "aspect_ratio": extra_params.get("aspect_ratio", "9:16"),
            "sound": extra_params.get("sound", "off"),
        }
        for key in ("cfg_scale", "negative_prompt"):
            if key in extra_params:
                payload[key] = extra_params[key]
        if image_url:
            payload["image"] = normalize_aigc2d_image_input(image_url)

        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                f"{_base(self.config)}/kling/v1/videos/{kind}",
                headers=_headers(self.config),
                json=payload,
            )
            submitted = await _json(response, "视频提交")

        upstream_id = str(_data(submitted, "视频提交").get("task_id") or "")
        if not upstream_id:
            raise RuntimeError("AIGC2D 视频提交未返回 task_id")
        return {
            "task_id": f"{kind}:{upstream_id}",
            "status": "submitted",
            "raw": submitted,
        }

    async def check_video_task(self, task_id: str) -> dict:
        kind, separator, upstream_id = task_id.partition(":")
        if (
            not separator
            or kind not in VIDEO_KINDS
            or not UPSTREAM_TASK_ID_PATTERN.fullmatch(upstream_id)
        ):
            raise ValueError(
                "AIGC2D 视频任务 ID 前缀无效，应为 image2video: 或 text2video:"
            )

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{_base(self.config)}/kling/v1/videos/{kind}/{upstream_id}",
                headers=_headers(self.config),
            )
            payload = await _json(response, "视频任务查询")

        data = _data(payload, "视频任务查询")
        raw_status = str(data.get("task_status") or "").lower()
        if raw_status in {"submitted", "pending", "queued", "processing"}:
            status = "processing"
        elif raw_status == "succeeded":
            status = "succeeded"
        else:
            status = "failed"

        video_url = None
        if status == "succeeded":
            videos = (data.get("task_result") or {}).get("videos") or []
            if videos and isinstance(videos[0], dict):
                video_url = videos[0].get("url")
            if not video_url:
                status = "failed"

        progress = 50 if status == "processing" else 0
        if status == "succeeded":
            progress = 100
        return {
            "status": status,
            "video_url": video_url,
            "progress": progress,
            "raw": payload,
        }
