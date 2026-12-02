"""阿里 Wan3.0 视频生成 Provider — 大景/氛围/批量素材专用。

特性：
- 单片段最长 30 秒（默认 15 秒甜点）
- 多模态输入：文本 + 图像（最多 10 张参考图）+ 文档
- 原生音频：对白 / BGM / 环境音 / 音效
- 智能时长推荐：8 / 15 / 30 自动选
- 视频续写：在已生成视频基础上往后延 5/15/30 秒

注意：本 provider 默认走阿里官方 API。如果未来需要走 AIGC2D / duoyuanx 等代理，
把 ``base_url`` 改成代理网关即可；payload 结构不变。
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Optional

import httpx

from ...config import STORAGE_DIR
from ..base import AIProviderConfig, BaseAIProvider


# ── 模型与时长 ──
WAN3_DEFAULT_MODEL = "wan3.0"
WAN3_FAST_MODEL = "wan3.0-fast"
WAN3_BATCH_MODEL = "wan3.0-batch"

WAN3_MODEL_ALIASES = {
    "wan3.0": WAN3_DEFAULT_MODEL,
    "wan3": WAN3_DEFAULT_MODEL,
    "wan3.0-fast": WAN3_FAST_MODEL,
    "wan3-fast": WAN3_FAST_MODEL,
    "wan3.0-batch": WAN3_BATCH_MODEL,
    "wan3-batch": WAN3_BATCH_MODEL,
}

# Wan3.0 支持的时长档位（秒）
WAN3_DURATION_CHOICES = (5, 8, 15, 30)

# 默认最大参考图（Wan3.0 官方文档：10 图 + 5 视频 + 5 音频 + N 文档）
WAN3_MAX_REFERENCE_IMAGES = 10
WAN3_MAX_DOCUMENTS = 5

# 文件大小限制（按阿里官方 100MB 限制）
WAN3_MAX_FILE_BYTES = 100 * 1024 * 1024

# 文档 MIME 白名单
WAN3_DOCUMENT_MIME_TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".md": "text/markdown",
    ".txt": "text/plain",
}

# 图像 MIME 白名单
WAN3_IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,199}$")

# 状态映射（Wan3.0 官方 vs DramaForge 内部）
_WAN3_STATUS_MAP = {
    "PENDING": "submitted",
    "QUEUED": "submitted",
    "RUNNING": "processing",
    "PROCESSING": "processing",
    "SUCCEEDED": "succeeded",
    "SUCCESS": "succeeded",
    "COMPLETED": "succeeded",
    "FAILED": "failed",
    "FAIL": "failed",
    "ERROR": "failed",
    "CANCELLED": "failed",
}


# ── 工具函数 ──
def _wan3_base_url(value: str) -> str:
    """统一 base_url 形态：剥尾斜杠，补 /v1（若未带）。"""
    base = value.rstrip("/")
    if base.endswith(("/v1", "/v2", "/v3")):
        return base
    return f"{base}/v1"


def _json_headers(config: AIProviderConfig) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }


def _json_compact(data, limit: int = 600) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False)
    except TypeError:
        text = str(data)
    return text[:limit]


def _raise_http_error(exc: httpx.HTTPStatusError, operation: str) -> RuntimeError:
    """统一 httpx 错误包装。"""
    status_code = exc.response.status_code
    hints = {
        400: "请求参数错误（payload 字段或模型名）",
        401: "API Key 无效或过期",
        403: "账号未开通 Wan3.0 权限或额度不足",
        404: "Base URL 或 endpoint 不匹配",
        413: "上传文件超过 100MB 限制",
        429: "请求频率受限",
    }
    hint = hints.get(status_code, "上游请求失败")
    body = (exc.response.text or "")[:600]
    return RuntimeError(
        f"Wan3.0{operation}返回 HTTP {status_code}（{hint}）: {body}"
    )


async def _response_json(response: httpx.Response, operation: str) -> dict:
    """校验 HTTP 状态 + 解析 JSON 响应。"""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _raise_http_error(exc, operation) from exc

    try:
        payload = response.json()
    except Exception as exc:
        raise RuntimeError(f"Wan3.0{operation}返回无效 JSON: {str(exc)[:300]}") from exc

    if not isinstance(payload, dict):
        raise RuntimeError(f"Wan3.0{operation}返回非 dict 响应: {_json_compact(payload)}")
    return payload


def _resolve_remote_inline(value: str, *, field_name: str = "image") -> str:
    """将本地文件路径解析为远程 URL 或 base64 data URI。

    抛出 ValueError 当文件路径无效；远程 URL 原样返回。
    """
    if not value:
        raise ValueError(f"Wan3.0 {field_name} 路径为空")
    if value.startswith(("http://", "https://", "data:")):
        return value

    if value.startswith("/storage/"):
        root = STORAGE_DIR.resolve()
        path = (root / value.removeprefix("/storage/")).resolve()
        if root not in path.parents and path != root:
            raise ValueError(f"Wan3.0 {field_name} 路径越出存储目录: {value}")
    else:
        path = Path(value).expanduser().resolve()
        if not path.is_absolute():
            path = (STORAGE_DIR / path).resolve()

    if not path.is_file():
        raise ValueError(f"Wan3.0 {field_name} 文件不存在: {value}")

    data = path.read_bytes()
    if len(data) > WAN3_MAX_FILE_BYTES:
        raise ValueError(
            f"Wan3.0 {field_name} 超过 {WAN3_MAX_FILE_BYTES // (1024*1024)}MB 限制: {path.name}"
        )
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _resolve_model(config: AIProviderConfig) -> str:
    """从 config.model 解析到 Wan3.0 官方模型名。"""
    raw = (config.model or WAN3_DEFAULT_MODEL).strip()
    return WAN3_MODEL_ALIASES.get(raw, raw)


def _resolve_duration(config: AIProviderConfig, requested: int | None = None) -> int:
    """从 requested / extra_params 解析合法时长，未知值就近吸附。"""
    extra = config.extra_params or {}
    candidates = []
    if requested:
        candidates.append(int(requested))
    if "duration" in extra:
        try:
            candidates.append(int(extra["duration"]))
        except (TypeError, ValueError):
            pass
    if not candidates:
        candidates.append(15)  # 默认 15s 甜点

    chosen = min(candidates, key=lambda d: min((abs(d - x), x) for x in WAN3_DURATION_CHOICES)[1])
    if chosen not in WAN3_DURATION_CHOICES:
        # 就近吸附
        chosen = min(WAN3_DURATION_CHOICES, key=lambda x: abs(x - chosen))
    return chosen


def _extract_video_url(result: dict) -> Optional[str]:
    """从 Wan3.0 任务查询响应中提取视频 URL。"""
    for key in ("video_url", "url", "download_url", "file_url", "mp4_url", "output"):
        value = result.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    data = result.get("data")
    if isinstance(data, dict):
        for key in ("video_url", "url", "download_url", "file_url", "output"):
            value = data.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
    videos = result.get("videos")
    if isinstance(videos, list) and videos:
        first = videos[0]
        if isinstance(first, dict):
            for key in ("video_url", "url", "download_url", "file_url", "mp4_url"):
                value = first.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return value
    return None


# ── 主 Provider 类 ──
class Wan3VideoProvider(BaseAIProvider):
    """Wan3.0 视频生成 — 大景/氛围/批量素材专用。"""

    def _model(self) -> str:
        return _resolve_model(self.config)

    def _endpoint(self, path: str) -> str:
        base = _wan3_base_url(self.config.base_url)
        return f"{base}/{path.lstrip('/')}"

    # ── 1. 基础接口（兼容 BaseAIProvider 调用方） ──

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        """基础文/图生视频接口（兼容现有 BaseAIProvider 调用方）。

        Args:
            prompt: 视频生成提示词
            image_url: 首帧图（本地路径或远程 URL）
            reference_images: 参考图列表，最多 10 张
            face_id: 角色 ID（暂未使用，Wan3.0 走参考图而非 face_id）

        Returns:
            {"task_id": ..., "status": "submitted", "raw": {...}}
        """
        del face_id  # Wan3.0 用 reference_images 实现一致性

        payload: dict = {
            "model": self._model(),
            "prompt": prompt,
        }

        # 首帧图
        if image_url:
            payload["first_frame_image"] = _resolve_remote_inline(image_url, field_name="首帧图")

        # 参考图（Wan3.0 上限 10 张）
        if reference_images:
            refs = [
                _resolve_remote_inline(item, field_name="参考图")
                for item in reference_images[:WAN3_MAX_REFERENCE_IMAGES]
            ]
            payload["reference_images"] = refs

        # 画质 / 时长默认（与 video_provider.merge_quality_defaults 对齐）
        from .video_provider import merge_quality_defaults

        ep = merge_quality_defaults(self.config.provider, self.config.extra_params)
        if "size" in ep:
            payload["size"] = ep["size"]
        if "fps" in ep:
            payload["fps"] = ep["fps"]
        if "quality" in ep:
            payload["quality"] = ep["quality"]
        if "duration" in ep or "with_audio" in ep:
            payload["duration"] = _resolve_duration(self.config)
        if ep.get("with_audio"):
            payload["with_audio"] = ep["with_audio"]

        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                self._endpoint("videos/generations"),
                headers=_json_headers(self.config),
                json=payload,
            )
            submitted = await _response_json(response, "视频提交")

        # Wan3.0 提交返回 task_id；不同子账户可能用 id/task_id/request_id
        task_id = str(
            submitted.get("task_id")
            or submitted.get("id")
            or submitted.get("request_id")
            or ""
        ).strip()
        if not task_id:
            raise RuntimeError(
                f"Wan3.0 视频提交未返回 task_id: {_json_compact(submitted)}"
            )
        if not _TASK_ID_PATTERN.fullmatch(task_id):
            raise RuntimeError(
                f"Wan3.0 任务 ID 格式非法: {task_id!r}（仅允许字母数字 ._-）"
            )

        return {"task_id": task_id, "status": "submitted", "raw": submitted}

    async def check_video_task(self, task_id: str) -> dict:
        """轮询视频任务状态。"""
        if not _TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError(f"Wan3.0 任务 ID 格式非法: {task_id!r}")

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                self._endpoint(f"videos/generations/{task_id}"),
                headers=_json_headers(self.config),
            )
            result = await _response_json(response, "视频任务查询")

        # 兼容多种 status 字段名
        raw_status = str(
            result.get("status")
            or result.get("task_status")
            or result.get("state")
            or ""
        ).upper()

        # 内部状态映射
        status = _WAN3_STATUS_MAP.get(raw_status, "processing")

        # 进度
        try:
            progress = max(0, min(100, int(result.get("progress", 0))))
        except (TypeError, ValueError):
            progress = 50 if status == "processing" else 0
        if status == "succeeded":
            progress = 100

        # 错误信息
        error_message = result.get("error_message") or result.get("error") or result.get("message")

        video_url = None
        if status == "succeeded":
            video_url = _extract_video_url(result)

        payload: dict = {
            "status": status,
            "video_url": video_url,
            "progress": progress,
            "raw": result,
        }
        if status == "failed" and error_message:
            payload["error"] = str(error_message)[:600]
        return payload

    # ── 2. Wan3.0 独家能力 ──

    async def generate_video_with_documents(
        self,
        prompt: str,
        documents: list[str],
        image_url: Optional[str] = None,
        duration: int = 30,
    ) -> dict:
        """文档→视频：把小说/剧本 DOCX/PDF/PPT 直接喂给 Wan3.0。

        Args:
            prompt: 视频生成提示词（指导模型怎么"理解"文档）
            documents: 文档文件路径列表（DOCX/PDF/PPT/XLS/MD/TXT），最多 5 个
            image_url: 可选首帧图
            duration: 时长（5/8/15/30），默认 30 秒拉满

        Returns:
            {"task_id": ..., "status": "submitted", "raw": {...}}
        """
        if not documents:
            raise ValueError("Wan3.0 documents 接口至少需要 1 个文档")

        duration_resolved = _resolve_duration(self.config, requested=duration)

        # 文档上传：远程 URL 直接传；本地文件转 base64 data URI
        doc_payloads: list[dict] = []
        for doc_path in documents[:WAN3_MAX_DOCUMENTS]:
            is_remote = doc_path.startswith(("http://", "https://"))
            inline = _resolve_remote_inline(doc_path, field_name="文档")
            if is_remote:
                doc_payloads.append({"url": inline})
            else:
                # inline 已经是 data: URI；保留文件名与 mime 元数据
                filename = doc_path.split("/")[-1].split("\\")[-1] or "document"
                doc_payloads.append(
                    {
                        "data": inline,
                        "filename": filename,
                        "mime": mimetypes.guess_type(filename)[0] or "application/octet-stream",
                    }
                )

        payload: dict = {
            "model": self._model(),
            "prompt": prompt,
            "documents": doc_payloads,
            "duration": duration_resolved,
        }
        if image_url:
            payload["first_frame_image"] = _resolve_remote_inline(image_url, field_name="首帧图")

        async with httpx.AsyncClient(timeout=180.0) as client:
            response = await client.post(
                self._endpoint("videos/generations/with-documents"),
                headers=_json_headers(self.config),
                json=payload,
            )
            submitted = await _response_json(response, "文档视频提交")

        task_id = str(
            submitted.get("task_id")
            or submitted.get("id")
            or submitted.get("request_id")
            or ""
        ).strip()
        if not task_id:
            raise RuntimeError(
                f"Wan3.0 文档视频提交未返回 task_id: {_json_compact(submitted)}"
            )
        return {"task_id": task_id, "status": "submitted", "raw": submitted}

    def recommend_duration(
        self,
        *,
        shot_type: str = "",
        has_dialogue: bool = False,
        dialogue_chars: int = 0,
        want_atmosphere: bool = False,
    ) -> int:
        """智能时长推荐：返回 8 / 15 / 30 之一。

        规则（保守落地版）：
        - 远景 / 全景 / 建立镜头 → 30s
        - 中景 + 有对白（> 15 字） → 15s
        - 中景无对白 / 对白短 → 15s
        - 近景 / 特写 + 有对白 → 8s
        - 想要氛围镜头 → 30s
        - 默认 → 15s（甜点位）
        """
        st = (shot_type or "").strip()

        if want_atmosphere:
            return 30
        if st in {"远景", "全景", "建立镜头", "establishing", "wide", "extreme_wide"}:
            return 30
        if st in {"近景", "特写", "close_up", "extreme_close_up"}:
            return 8 if has_dialogue else 8
        if st in {"中景", "medium", "medium_shot"}:
            if has_dialogue and dialogue_chars > 30:
                return 15
            return 15
        # 默认 15s
        return 15

    async def generate_video_with_native_audio(
        self,
        prompt: str,
        audio_inputs: Optional[list[str]] = None,
        image_url: Optional[str] = None,
        duration: int = 15,
    ) -> dict:
        """原生音频视频生成：模型直接生成对白 / BGM / 环境音 / 音效。

        Args:
            prompt: 视频生成提示词（含对白参考）
            audio_inputs: 可选 BGM/对白音频参考（最多 5 段），本接口不强依赖
            image_url: 首帧图
            duration: 时长（5/8/15/30），默认 15s

        Returns:
            {"task_id": ..., "status": "submitted", "raw": {...}}
        """
        duration_resolved = _resolve_duration(self.config, requested=duration)

        payload: dict = {
            "model": self._model(),
            "prompt": prompt,
            "duration": duration_resolved,
            "with_audio": "on",
            "audio_generation": {
                "dialogue": True,
                "bgm": True,
                "sfx": True,
                "ambient": True,
            },
        }
        if image_url:
            payload["first_frame_image"] = _resolve_remote_inline(image_url, field_name="首帧图")
        if audio_inputs:
            payload["audio_references"] = audio_inputs[:5]

        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                self._endpoint("videos/generations/with-audio"),
                headers=_json_headers(self.config),
                json=payload,
            )
            submitted = await _response_json(response, "原生音频视频提交")

        task_id = str(
            submitted.get("task_id")
            or submitted.get("id")
            or submitted.get("request_id")
            or ""
        ).strip()
        if not task_id:
            raise RuntimeError(
                f"Wan3.0 原生音频视频提交未返回 task_id: {_json_compact(submitted)}"
            )
        return {"task_id": task_id, "status": "submitted", "raw": submitted}

    async def extend_video(
        self,
        source_task_id: str,
        continue_prompt: str,
        extend_seconds: int = 15,
    ) -> dict:
        """视频续写：在已生成视频基础上往后延 5/15/30 秒。

        Args:
            source_task_id: 源视频任务 ID（必须已 succeeded）
            continue_prompt: 续写部分的提示词
            extend_seconds: 延长时长（5/8/15/30），默认 15s

        Returns:
            {"task_id": ..., "status": "submitted", "raw": {...}}
        """
        if not _TASK_ID_PATTERN.fullmatch(source_task_id):
            raise ValueError(f"Wan3.0 源任务 ID 非法: {source_task_id!r}")

        duration_resolved = _resolve_duration(self.config, requested=extend_seconds)

        payload: dict = {
            "model": self._model(),
            "source_task_id": source_task_id,
            "prompt": continue_prompt,
            "extend_seconds": duration_resolved,
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                self._endpoint("videos/extensions"),
                headers=_json_headers(self.config),
                json=payload,
            )
            submitted = await _response_json(response, "视频续写提交")

        task_id = str(
            submitted.get("task_id")
            or submitted.get("id")
            or submitted.get("request_id")
            or ""
        ).strip()
        if not task_id:
            raise RuntimeError(
                f"Wan3.0 视频续写提交未返回 task_id: {_json_compact(submitted)}"
            )
        return {"task_id": task_id, "status": "submitted", "raw": submitted}