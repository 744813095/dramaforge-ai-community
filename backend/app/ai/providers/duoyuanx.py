"""DuoyuanX Kling video provider."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Optional

import httpx

from ...config import STORAGE_DIR
from ..base import AIProviderConfig, BaseAIProvider, VideoTaskNotFoundError


DEFAULT_MODEL = "kling-3.0-omni-720p-ref-mute"
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,199}$")
IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
PROCESSING_TASK_STATUSES = {
    "submitted",
    "pending",
    "queued",
    "in_progress",
    "processing",
}
SUCCESS_TASK_STATUSES = {"completed", "succeeded"}
FAILED_TASK_STATUSES = {"failed", "cancelled", "error"}


def normalize_duoyuanx_base_url(value: str) -> str:
    """Return a DuoyuanX API base ending in exactly one ``/v1``."""
    base = value.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def _json_headers(config: AIProviderConfig) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }


async def _response_json(response, operation: str) -> dict:
    _raise_for_status(response, operation)
    try:
        payload = response.json()
    except Exception as exc:
        raise RuntimeError(f"多元星{operation}返回无效 JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"多元星{operation}返回无效 JSON 对象")
    return payload


def _raise_for_status(response, operation: str) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        if operation == "视频任务查询" and status_code == 400:
            try:
                error_payload = exc.response.json()
            except Exception:
                error_payload = None
            if isinstance(error_payload, dict):
                code = str(error_payload.get("code") or "").strip().lower()
                message = str(error_payload.get("message") or "").strip().lower()
                if "task_not_exist" in {code, message}:
                    raise VideoTaskNotFoundError("多元星视频任务不存在") from exc
        hints = {
            401: "API Key 无效或无权限",
            403: "API Key 无效或无权限",
            404: "Base URL 或接口路径不匹配",
            429: "请求频率受限",
        }
        hint = hints.get(status_code, "上游请求失败")
        body = exc.response.text[:600]
        raise RuntimeError(
            f"多元星{operation}返回 HTTP {status_code}（{hint}）: {body}"
        ) from exc


class DuoyuanXVideoProvider(BaseAIProvider):
    """Generate Kling video tasks through DuoyuanX's ``/v1/videos`` API."""

    async def _prepare_image(self, client, value: str) -> str:
        if value.startswith(("http://", "https://")):
            return value

        root = STORAGE_DIR.resolve()
        if value.startswith("/storage/"):
            path = (root / value.removeprefix("/storage/")).resolve()
        else:
            candidate = Path(value).expanduser()
            path = (
                candidate if candidate.is_absolute() else root / candidate
            ).resolve()

        if path == root or root not in path.parents:
            raise ValueError("多元星首帧图片路径越出存储目录")
        if not path.is_file():
            raise ValueError(f"多元星首帧图片不存在: {value}")

        content_type = IMAGE_CONTENT_TYPES.get(path.suffix.lower())
        if not content_type:
            raise ValueError("多元星首帧图片仅支持 PNG/JPEG/WebP")

        base = normalize_duoyuanx_base_url(self.config.base_url)
        response = await client.put(
            f"{base}/file/upload",
            headers=_json_headers(self.config),
            json={"headers": {"Content-Type": content_type}, "params": {}},
        )
        upload = await _response_json(response, "首帧上传凭证")
        upload_url = upload.get("upload_url")
        download_url = upload.get("download_url")
        if not upload_url or not download_url:
            raise RuntimeError("多元星首帧上传凭证缺少上传或下载地址")

        response = await client.put(
            upload_url,
            headers={"Content-Type": content_type},
            content=path.read_bytes(),
        )
        _raise_for_status(response, "首帧文件上传")
        return str(download_url)

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
        *,
        aspect_ratio: Optional[str] = None,
    ) -> dict:
        del reference_images, face_id

        payload = {
            "model": self.config.model or DEFAULT_MODEL,
            "prompt": prompt,
            "seconds": "5",
            "size": "1280x720" if aspect_ratio == "16:9" else "720x1280",
            "metadata": {
                "output_config": {
                    "duration": 5,
                    "resolution": "720P",
                    "aspect_ratio": "16:9" if aspect_ratio == "16:9" else "9:16",
                    "audio_generation": "Disabled",
                }
            },
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            if image_url:
                payload["image"] = await self._prepare_image(client, image_url)
            response = await client.post(
                f"{normalize_duoyuanx_base_url(self.config.base_url)}/videos",
                headers=_json_headers(self.config),
                json=payload,
            )
            submitted = await _response_json(response, "视频提交")

        task_id = str(submitted.get("id") or submitted.get("task_id") or "")
        if not task_id:
            raise RuntimeError("多元星视频提交未返回 id 或 task_id")
        return {"task_id": task_id, "status": "submitted", "raw": submitted}

    async def check_video_task(self, task_id: str) -> dict:
        if not TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError("多元星视频任务 ID 无效")

        base = normalize_duoyuanx_base_url(self.config.base_url)
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{base}/videos/{task_id}",
                headers=_json_headers(self.config),
            )
            payload = await _response_json(response, "视频任务查询")

        raw_status = str(payload.get("status") or "").strip().lower()
        if raw_status in PROCESSING_TASK_STATUSES or (
            raw_status and raw_status not in SUCCESS_TASK_STATUSES | FAILED_TASK_STATUSES
        ):
            raw_progress = payload.get("progress")
            try:
                progress = max(0, min(99, int(raw_progress)))
            except (TypeError, ValueError):
                progress = 0 if raw_status in {"submitted", "queued"} else 50
            return {
                "status": "processing",
                "video_url": None,
                "progress": progress,
                "raw": payload,
            }

        if raw_status in SUCCESS_TASK_STATUSES:
            metadata = payload.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            video_url = (
                payload.get("video_url")
                or metadata.get("video_url")
                or metadata.get("url")
            )
            if video_url:
                return {
                    "status": "succeeded",
                    "video_url": str(video_url),
                    "progress": 100,
                    "raw": payload,
                }
            return {
                "status": "failed",
                "video_url": None,
                "progress": 0,
                "error": "多元星视频任务完成但未返回视频 URL",
                "raw": payload,
            }

        error = payload.get("error")
        return {
            "status": "failed",
            "video_url": None,
            "progress": 0,
            "error": str(error or f"多元星视频任务失败: {raw_status or 'empty'}"),
            "raw": payload,
        }
