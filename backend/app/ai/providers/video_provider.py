"""视频生成 Provider — 支持智谱 CogVideo 和 MiniMax"""

import base64
import asyncio
import hashlib
import json
import math
import mimetypes
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
import httpx
from typing import Optional
from urllib.parse import urlparse, urlunparse
from weakref import WeakKeyDictionary
from ..base import BaseAIProvider, AIProviderConfig
from ...config import STORAGE_DIR


def _remote_image_input(value: str) -> str:
    """Convert local images into data URIs accepted by remote video APIs."""
    if not value or value.startswith(("http://", "https://", "data:image/")):
        return value
    if value.startswith("/storage/"):
        root = STORAGE_DIR.resolve()
        path = (root / value.removeprefix("/storage/")).resolve()
        if root not in path.parents and path != root:
            return value
    else:
        path = Path(value).expanduser()
    if not path.is_file():
        return value
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _compact_response(data, limit: int = 600) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False)
    except TypeError:
        text = str(data)
    return text[:limit]


def _http_error_message(exc: httpx.HTTPStatusError, provider: str) -> str:
    body = exc.response.text[:600] if exc.response is not None else ""
    return f"{provider} 视频接口返回 HTTP {exc.response.status_code}: {body}"


def _failed_task_from_error_response(exc: httpx.HTTPStatusError) -> Optional[dict]:
    try:
        result = exc.response.json()
    except Exception:
        return None
    raw_status = str(result.get("task_status") or result.get("status") or "").upper()
    if raw_status in {"FAIL", "FAILED", "ERROR"} or result.get("error"):
        return {
            "status": "failed",
            "video_url": None,
            "progress": 0,
            "raw": result,
        }
    return None


def _contains_rate_limit(value) -> bool:
    """Recognize Agnes' HTTP and body-level status-query throttling envelopes."""
    if isinstance(value, dict):
        code = value.get("code")
        if str(code).strip().lower() in {"429", "rate_limit_exceeded"}:
            return True
        return any(_contains_rate_limit(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_rate_limit(item) for item in value)
    if isinstance(value, str):
        lowered = value.lower()
        return "rate limit" in lowered and (
            "exceed" in lowered or "429" in lowered or "status query" in lowered
        )
    return False


def _retry_after_seconds(headers) -> Optional[int]:
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return None
    try:
        value = math.ceil(float(raw))
        return value if value >= 0 else None
    except (TypeError, ValueError, OverflowError):
        try:
            return max(0, math.ceil(parsedate_to_datetime(raw).timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError):
            return None


def _rate_limited_task_from_response(response, payload=None) -> Optional[dict]:
    if payload is None:
        try:
            payload = response.json()
        except Exception:
            payload = {}
    if getattr(response, "status_code", None) != 429 and not _contains_rate_limit(
        payload
    ):
        return None
    return {
        "status": "rate_limited",
        "video_url": None,
        "progress": 0,
        "retry_after": _retry_after_seconds(getattr(response, "headers", {})),
        "raw": payload,
    }


def video_query_id(result: dict) -> str:
    """Return the provider identifier that must be used to retrieve a video."""
    return str(
        result.get("video_id")
        or result.get("task_id")
        or result.get("id")
        or ""
    )


AGNES_OUTPUT_ROOT = "https://cos-platform-outputs.agnes-ai.cn/videos"

# 部分旧国内任务的回包指向国际站且路径带模型档位。只有原址下载失败后才尝试国内对象。
AGNES_INTERNATIONAL_OUTPUT_HOST = "platform-outputs.agnes-ai.space"
AGNES_OUTPUT_HOST = "cos-platform-outputs.agnes-ai.cn"
_AGNES_TIER_SUFFIX = re.compile(r"-(flash|pro|turbo|fast|beta|preview)$")


def agnes_output_family(model: Optional[str]) -> str:
    """成片对象键里的「模型家族」名：`agnes-video-2.5-flash` → `agnes-video-2.5`。"""
    name = (model or "").strip()
    stripped = _AGNES_TIER_SUFFIX.sub("", name)
    return stripped or name


def normalize_agnes_output_url(url: Optional[str]) -> Optional[str]:
    """Build the alternate object URL used by legacy domestic Agnes jobs."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return url
    parsed = urlparse(url)
    host = parsed.netloc
    if host == AGNES_INTERNATIONAL_OUTPUT_HOST:
        host = AGNES_OUTPUT_HOST
    elif host != AGNES_OUTPUT_HOST:
        return url  # 不是 agnes 的 CDN，原样返回
    segments = [seg for seg in parsed.path.split("/") if seg]
    segments = [
        agnes_output_family(seg) if seg.startswith("agnes-video-") else seg
        for seg in segments
    ]
    return urlunparse(
        ("https", host, "/" + "/".join(segments), parsed.params, parsed.query, parsed.fragment)
    )
_AGNES_SAFE_PATH = re.compile(r"^[A-Za-z0-9._-]+$")

# Agnes i2v 默认画布：竖屏 9:16，宽为 64 像素倍数且 ≥1080，抵消低分辨率放大导致的糊。
# 原为 768×1344（放大到 1080 才交付，先天损失清晰度）。如模型拒绝该尺寸，
# 可在 provider 配置的 extra_params 里用 width/height 覆盖。
AGNES_I2V_WIDTH = 1088
AGNES_I2V_HEIGHT = 1920
AGNES_I2V_SIZE = f"{AGNES_I2V_WIDTH}x{AGNES_I2V_HEIGHT}"

# 画布字段只有**旧版 v2 模型**接受。实测 `agnes-video-2.5` 会直接 400：
#   {"message":"height 是禁止字段","data":{"param":"height"}}
#   {"message":"frame_rate 不是允许的请求字段"}
# 之前代码对所有模型都硬编码 height/width/num_frames/frame_rate，导致配置里
# 换成 2.5 之后所有 i2v 请求全部 400（漫剧 hybrid 与引流片同样受影响）。
AGNES_CANVAS_MODELS = ("agnes-video-v2.0", "agnes-video-v2", "agnes-video-v1")


def agnes_canvas_fields(model: str) -> dict:
    """按模型能力返回画布字段：旧模型给尺寸+帧参数，新模型只给 size。"""
    name = (model or "").strip().lower()
    if any(name.startswith(prefix) for prefix in AGNES_CANVAS_MODELS):
        return {
            "height": AGNES_I2V_HEIGHT,
            "width": AGNES_I2V_WIDTH,
            "num_frames": 121,
            "frame_rate": 24,
        }
    return {"size": AGNES_I2V_SIZE}


# agnes-video-2.5 的合法 mode 只有三个（官方文档 wiki.agnes-ai.com/zh-Hans/docs/agnes-video-25）：
#   text / keyframe / reference —— **没有 image2video**（发了就 400 "mode 无效"）
# 图生视频用 `keyframe`，且首帧字段名是 **`first_frame`**，不是 `image`。
AGNES_V25_MODES = ("text", "keyframe", "reference")
AGNES_V25_I2V_MODE = "keyframe"
# 文档只列出 720P；2.5 不接受 height/width/num_frames/frame_rate（那是旧 v2.0 专有），
# 也不接受 duration（用 seconds，字符串）。
AGNES_V25_DEFAULT_SIZE = "720P"
AGNES_V25_DEFAULT_SECONDS = "5"


def is_legacy_agnes(model: str) -> bool:
    """旧版 v2.0 系模型（用 height/width/num_frames/frame_rate 那套参数）。"""
    name = (model or "").strip().lower()
    return any(name.startswith(prefix) for prefix in AGNES_CANVAS_MODELS)


def agnes_mode(config, *, has_image: bool) -> str:
    """解析 Agnes 2.5 的 mode：extra_params 显式优先，否则按有无首帧图选。

    合法值只有 text / keyframe / reference。
    """
    extra = getattr(config, "extra_params", None) or {}
    explicit = str(extra.get("mode") or "").strip().lower()
    if explicit in AGNES_V25_MODES:
        return explicit
    return AGNES_V25_I2V_MODE if has_image else "text"


def agnes_v25_payload(
    config, *, prompt: str, aspect_ratio: str = "9:16"
) -> dict:
    """agnes-video-2.5 的基础 payload（不含首帧字段）。

    首帧由调用方按 `agnes_image_field()` 写入 —— 2.5 用 `first_frame`，
    旧版用 `image`。
    """
    extra = getattr(config, "extra_params", None) or {}
    model = (getattr(config, "model", "") or "agnes-video-2.5").strip()
    return {
        "model": model,
        "prompt": prompt,
        "seconds": str(extra.get("seconds") or AGNES_V25_DEFAULT_SECONDS),
        "size": str(extra.get("size") or AGNES_V25_DEFAULT_SIZE),
        "aspect_ratio": str(extra.get("aspect_ratio") or aspect_ratio),
    }


def agnes_image_field(model: str) -> str:
    """首帧图片字段名：旧版 `image`，2.5 是 `first_frame`。"""
    return "image" if is_legacy_agnes(model) else "first_frame"


# 允许被 extra_params 覆盖/补充的 Agnes 视频字段
AGNES_OVERRIDABLE_FIELDS = (
    "mode", "size", "seconds", "aspect_ratio", "duration",
    "first_frame", "last_frame", "images", "duration",
    "height", "width", "num_frames", "frame_rate",
    "negative_prompt", "seed",
)

# ── 视频画质默认（集中配置）──
# 各视频 provider 的推荐高画质默认参数。仅作为默认值——用户在 provider 的
# extra_params 里显式配置的同名键始终优先。只包含各 provider 代码已支持读取的参数，
# 保证不会给接口塞入未知字段。漫剧竖屏交付，统一 9:16 + 1080p。
VIDEO_QUALITY_DEFAULTS: dict[str, dict] = {
    "zhipu": {"quality": "quality", "size": "1080x1920", "fps": 30},
    "kling": {"aspect_ratio": "9:16", "mode": "pro"},
    "jimeng": {"aspect_ratio": "9:16"},
    # Wan3.0（阿里）— 大景/氛围/批量素材专用
    "wan3": {
        "size": "1080x1920",          # 9:16 竖屏
        "fps": 30,
        "quality": "high",
        "duration": 15,               # 默认 15 秒（甜点位）
        "with_audio": "auto",         # 默认走智能推荐
    },
    "wan3-fast": {
        "size": "1080x1920",
        "fps": 24,
        "duration": 8,                # 快速版默认短镜头
        "with_audio": "off",
    },
    "wan3-batch": {                  # 文档→视频工作流专用
        "size": "1080x1920",
        "fps": 30,
        "duration": 30,              # 批量素材默认拉满
        "with_audio": "on",          # 一次拿完整 BGM+对白
    },
}


def merge_quality_defaults(provider: str, extra_params: Optional[dict]) -> dict:
    """将集中画质默认与用户 extra_params 合并（用户优先）。"""
    merged = dict(VIDEO_QUALITY_DEFAULTS.get(provider, {}))
    if extra_params:
        merged.update(extra_params)
    return merged


def agnes_cdn_video_url(model: Optional[str], task_id: Optional[str]) -> Optional[str]:
    """Agnes 成片固定落在 platform-outputs CDN；状态接口偶发不回传 URL。

    注意：对象键用的是**模型家族名**（`agnes-video-2.5-flash` → `agnes-video-2.5`），
    带档位后缀的路径是 404（2026-10-13 实测）。
    """
    model_name = agnes_output_family(model or "agnes-video-v2.0")
    tid = (task_id or "").strip()
    if not model_name or not tid:
        return None
    if not _AGNES_SAFE_PATH.fullmatch(model_name) or not _AGNES_SAFE_PATH.fullmatch(tid):
        return None
    return f"{AGNES_OUTPUT_ROOT}/{model_name}/{tid}.mp4"


def _first_http_url(*values) -> Optional[str]:
    for value in values:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith(("http://", "https://")):
                return text
        elif isinstance(value, dict):
            found = _first_http_url(
                value.get("video_url"),
                value.get("download_url"),
                value.get("content_url"),
                value.get("url"),
                value.get("file_url"),
                value.get("mp4_url"),
                value.get("output"),
                value.get("result"),
                value.get("video"),
                value.get("metadata"),
            )
            if found:
                return found
        elif isinstance(value, (list, tuple)):
            for item in value:
                found = _first_http_url(item)
                if found:
                    return found
    return None


def extract_agnes_video_url(
    result: dict,
    *,
    model: Optional[str] = None,
    query_id: Optional[str] = None,
) -> Optional[str]:
    """Parse Agnes status payloads and fall back to the known CDN object key."""
    if not isinstance(result, dict):
        return agnes_cdn_video_url(model, query_id)

    direct = _first_http_url(
        result.get("video_url"),
        result.get("download_url"),
        result.get("content_url"),
        result.get("metadata"),
        result.get("url"),
        result.get("file_url"),
        result.get("mp4_url"),
        result.get("output"),
        result.get("result"),
        result.get("data"),
        result.get("videos"),
        result.get("video_result"),
        result.get("video_results"),
    )
    if direct:
        return direct

    # remixed_from_video_id 不是可播放地址，不能当 URL。
    candidates = []
    for key in ("task_id", "id", "video_id"):
        value = str(result.get(key) or "").strip()
        if value and value not in candidates:
            candidates.append(value)
    qid = str(query_id or "").strip()
    if qid and qid not in candidates:
        candidates.insert(0, qid)
    for candidate in candidates:
        guessed = agnes_cdn_video_url(model, candidate)
        if guessed:
            return guessed
    return None


VIDEO_STATUS_QUERY_INTERVAL_SECONDS = 4.0
VIDEO_STATUS_QUERY_MAX_BACKOFF_SECONDS = 120.0


@dataclass
class _VideoStatusQueryGateState:
    lock: asyncio.Lock
    next_query_at: float = 0.0
    rate_limit_count: int = 0


_video_status_query_gates: WeakKeyDictionary = WeakKeyDictionary()


def video_account_key(provider) -> str:
    config = getattr(provider, "config", None)
    identity = [(getattr(config, "base_url", "") or "").rstrip("/"), getattr(config, "api_key", "")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _video_status_query_gate(provider) -> _VideoStatusQueryGateState:
    loop = asyncio.get_running_loop()
    gates = _video_status_query_gates.setdefault(loop, {})
    key = video_account_key(provider)
    state = gates.get(key)
    if state is None:
        state = _VideoStatusQueryGateState(lock=asyncio.Lock())
        gates[key] = state
    return state


async def check_video_task_throttled(provider, query_id: str) -> dict:
    """Serialize status queries and share rate-limit cooldown across call paths."""
    loop = asyncio.get_running_loop()
    state = _video_status_query_gate(provider)
    async with state.lock:
        delay = max(0.0, state.next_query_at - loop.time())
        if delay:
            await asyncio.sleep(delay)
        result = await provider.check_video_task(query_id)
        now = loop.time()
        if result.get("status") == "rate_limited":
            state.rate_limit_count += 1
            retry_after = result.get("retry_after")
            try:
                retry_delay = float(retry_after)
            except (TypeError, ValueError):
                retry_delay = min(
                    VIDEO_STATUS_QUERY_MAX_BACKOFF_SECONDS,
                    5.0 * (2 ** (state.rate_limit_count - 1)),
                )
            retry_delay = max(VIDEO_STATUS_QUERY_INTERVAL_SECONDS, retry_delay)
            state.next_query_at = now + retry_delay
        else:
            state.rate_limit_count = 0
            state.next_query_at = now + VIDEO_STATUS_QUERY_INTERVAL_SECONDS
        return result


class ZhipuVideoProvider(BaseAIProvider):
    """智谱 CogVideo 视频生成"""

    MODEL_ALIASES = {
        "CogVideoX-Flash": "cogvideox-flash",
        "cogvideox-flash": "cogvideox-flash",
        "CogVideoX": "cogvideox",
        "CogVideoX-2": "cogvideox-2",
        "CogVideoX-3": "cogvideox-3",
        "cogvideox-3": "cogvideox-3",
    }

    def _model(self) -> str:
        model = (self.config.model or "cogvideox-flash").strip()
        return self.MODEL_ALIASES.get(
            model, model.lower() if model.startswith("CogVideoX") else model
        )

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
        *,
        aspect_ratio: Optional[str] = None,
        retry_admission: bool = True,
    ) -> dict:
        import asyncio

        url = f"{self.config.base_url.rstrip('/')}/videos/generations"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        payload = {
            "model": self._model(),
            "prompt": prompt,
        }
        if image_url:
            payload["image_url"] = _remote_image_input(image_url)
        # 智谱 CogVideo 官方接口只接收 prompt / image_url 等核心字段；
        # 多角色参考图应提前融合到首帧图，直接传 reference_images 容易被接口拒绝。
        if face_id:
            payload["face_id"] = face_id
        ep = merge_quality_defaults(self.config.provider, self.config.extra_params)
        for key in ("quality", "with_audio", "size", "fps", "duration"):
            if key in ep:
                payload[key] = ep[key]
        if aspect_ratio == "16:9":
            payload["size"] = "1920x1080"

        max_retries = 3 if retry_admission else 1
        for attempt in range(max_retries):
            async with httpx.AsyncClient(timeout=120.0) as client:
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    if resp.status_code == 429 and attempt < max_retries - 1:
                        await asyncio.sleep(15 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    result = resp.json()
                except httpx.HTTPStatusError as exc:
                    raise RuntimeError(_http_error_message(exc, "智谱")) from exc
                except httpx.HTTPError as exc:
                    raise RuntimeError(
                        f"智谱视频接口请求失败: {str(exc)[:300]}"
                    ) from exc

                task_id = result.get("id") or result.get("task_id") or ""
                raw_status = str(
                    result.get("task_status") or result.get("status") or ""
                ).upper()
                if raw_status in {"FAIL", "FAILED", "ERROR"}:
                    raise RuntimeError(f"智谱视频提交失败: {_compact_response(result)}")
                if not task_id:
                    raise RuntimeError(
                        f"智谱视频未返回任务 ID: {_compact_response(result)}"
                    )
                return {
                    "task_id": task_id,
                    "status": "submitted",
                    "raw": result,
                }
        raise Exception("视频生成请求失败：多次重试后仍被限流")

    async def check_video_task(self, task_id: str) -> dict:
        url = f"{self.config.base_url.rstrip('/')}/async-result/{task_id}"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                result = resp.json()
            except httpx.HTTPStatusError as exc:
                limited = _rate_limited_task_from_response(exc.response)
                if limited:
                    return limited
                failed = _failed_task_from_error_response(exc)
                if failed and str(failed["raw"].get("task_status", "")).upper() in {"FAIL", "FAILED", "ERROR"}:
                    return failed
                raise RuntimeError(_http_error_message(exc, "智谱")) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(f"智谱视频任务查询失败: {str(exc)[:300]}") from exc

            # 智谱 async-result 返回 task_status: PROCESSING / SUCCESS / FAIL
            raw_status = result.get("task_status", "PROCESSING")
            status_map = {
                "PROCESSING": "processing",
                "SUCCESS": "succeeded",
                "FAIL": "failed",
                "FAILED": "failed",
            }
            status = status_map.get(raw_status, raw_status.lower())

            video_url = None
            if status == "succeeded":
                video_results = result.get("video_result", [])
                if video_results and isinstance(video_results, list):
                    video_url = video_results[0].get("url", "")
                elif isinstance(video_results, dict):
                    video_url = video_results.get("url", "")

            return {
                "status": status,
                "video_url": video_url,
                "progress": 100
                if status == "succeeded"
                else (50 if status == "processing" else 0),
                "raw": result,
            }


class MiniMaxVideoProvider(BaseAIProvider):
    """MiniMax 视频生成"""

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        url = f"{self.config.base_url.rstrip('/')}/video_generation"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        payload = {
            "model": self.config.model or "MiniMax-Hailuo-01",
            "prompt": prompt,
        }
        if image_url:
            payload["first_frame_image"] = image_url
        if reference_images:
            payload["reference_images"] = reference_images
        if face_id:
            payload["face_id"] = face_id

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            result = resp.json()

            task_id = result.get("task_id", "")
            return {
                "task_id": task_id,
                "status": "submitted",
                "raw": result,
            }

    async def check_video_task(self, task_id: str) -> dict:
        url = f"{self.config.base_url.rstrip('/')}/query/video_generation"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
        }
        params = {"task_id": task_id}

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                resp = await client.get(url, headers=headers, params=params)
                resp.raise_for_status()
                result = resp.json()
            except httpx.HTTPStatusError as exc:
                failed = _failed_task_from_error_response(exc)
                if failed:
                    return failed
                raise RuntimeError(_http_error_message(exc, "MiniMax")) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(
                    f"MiniMax 视频任务查询失败: {str(exc)[:300]}"
                ) from exc

            status_map = {
                "Queueing": "submitted",
                "Preparing": "processing",
                "Processing": "processing",
                "Success": "succeeded",
                "Fail": "failed",
            }
            raw_status = result.get("status", "")
            status = status_map.get(raw_status, raw_status.lower())

            video_url = None
            if status == "succeeded":
                video_url = result.get("file_id", "")

            return {
                "status": status,
                "video_url": video_url,
                "progress": 100
                if status == "succeeded"
                else (50 if status == "processing" else 0),
                "raw": result,
            }


class AgnesVideoProvider(BaseAIProvider):
    """Agnes AI 视频生成（agnes-video-v2.0）"""

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
        aspect_ratio: Optional[str] = None,
        retry_admission: bool = True,
    ) -> dict:
        import asyncio

        url = f"{self.config.base_url.rstrip('/')}/videos"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        model = self.config.model or "agnes-video-v2.0"
        legacy = is_legacy_agnes(model)
        if legacy:
            payload: dict = {
                "model": model,
                "prompt": prompt,
                "height": AGNES_I2V_HEIGHT,
                "width": AGNES_I2V_WIDTH,
                "num_frames": 121,
                "frame_rate": 24,
            }
        else:
            # 2.5：seconds/size/aspect_ratio + 必填 mode（text|keyframe|reference）
            payload = agnes_v25_payload(self.config, prompt=prompt)
        selected_image = (image_url or "").strip()
        if not selected_image:
            seen_images: set[str] = set()
            for item in reference_images or []:
                candidate = str(item or "").strip()
                if not candidate or candidate in seen_images:
                    continue
                seen_images.add(candidate)
                selected_image = candidate
                break
        if selected_image:
            # 字段名随模型不同：2.5 用 first_frame，旧版用 image
            payload[agnes_image_field(model)] = _remote_image_input(selected_image)
        if not legacy:
            payload["mode"] = agnes_mode(self.config, has_image=bool(selected_image))
        if self.config.extra_params:
            for key in AGNES_OVERRIDABLE_FIELDS:
                if key in self.config.extra_params:
                    payload[key] = self.config.extra_params[key]

        if not legacy and selected_image and "aspect_ratio" in payload:
            # keyframe/reference 模式的输出宽高比跟随输入图片；带 aspect_ratio 会被 400 拒绝
            #（供应商 2026-11-29 起新规："keyframe 模式不能设置 aspect_ratio"）。
            payload.pop("aspect_ratio")

        if aspect_ratio == "16:9":
            if legacy:
                payload.update(width=AGNES_I2V_HEIGHT, height=AGNES_I2V_WIDTH)
            elif not selected_image:
                payload["aspect_ratio"] = aspect_ratio

        max_retries = 3 if retry_admission else 1
        for attempt in range(max_retries):
            async with httpx.AsyncClient(timeout=120.0) as client:
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    queue_full = resp.status_code == 503 and "video_queue_full" in resp.text
                    if (resp.status_code == 429 or queue_full) and attempt < max_retries - 1:
                        await asyncio.sleep(15 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    result = resp.json()
                except httpx.HTTPStatusError as exc:
                    raise RuntimeError(_http_error_message(exc, "Agnes")) from exc
                except httpx.HTTPError as exc:
                    raise RuntimeError(
                        f"Agnes 视频接口请求失败: {str(exc)[:300]}"
                    ) from exc

                task_id = result.get("task_id") or result.get("id") or ""
                video_id = result.get("video_id") or ""
                raw_status = str(result.get("status") or "").lower()
                if raw_status in {"fail", "failed", "error"}:
                    raise RuntimeError(
                        f"Agnes 视频提交失败: {_compact_response(result)}"
                    )
                if not (task_id or video_id):
                    raise RuntimeError(
                        f"Agnes 视频未返回任务 ID: {_compact_response(result)}"
                    )
                return {
                    "task_id": task_id,
                    "video_id": video_id,
                    "status": "submitted",
                    "raw": result,
                }
        raise Exception("视频生成请求失败：多次重试后仍被限流")

    async def check_video_task(self, task_id: str) -> dict:
        # 新任务必须用 video_id 走官方 /agnesapi；历史 task_id 只走 legacy 端点。
        # 不在一次轮询里跨端点回退，避免错误 ID 和双倍查询共同触发状态查询限流。
        base = self.config.base_url.rstrip("/")
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
        }

        # /agnesapi 挂在域名根路径，而不是 /v1 下；从 base 去掉 /v1 后缀以拼出官方查询地址。
        api_root = base[:-3] if base.endswith("/v1") else base
        is_video_id = task_id.startswith("video_")
        url = f"{api_root}/agnesapi" if is_video_id else f"{base}/videos/{task_id}"
        params = (
            {
                "video_id": task_id,
                "model_name": self.config.model or "agnes-video-v2.0",
            }
            if is_video_id
            else None
        )

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                resp = await client.get(url, headers=headers, params=params)
                try:
                    result = resp.json()
                except Exception:
                    result = {}
                rate_limited = _rate_limited_task_from_response(resp, result)
                if rate_limited:
                    return rate_limited
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                failed = _failed_task_from_error_response(exc)
                if failed:
                    return failed
                raise RuntimeError(_http_error_message(exc, "Agnes")) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(
                    f"Agnes 视频任务查询失败: {str(exc)[:300]}"
                ) from exc

            raw_status = str(result.get("status") or "").lower()
            status_map = {
                "queued": "processing",
                "in_progress": "processing",
                "processing": "processing",
                "completed": "succeeded",
                "succeeded": "succeeded",
                "success": "succeeded",
                "failed": "failed",
                "fail": "failed",
                "error": "failed",
            }
            status = status_map.get(raw_status, raw_status)

            video_url = None
            if status == "succeeded":
                video_url = extract_agnes_video_url(
                    result,
                    model=self.config.model or "agnes-video-v2.0",
                    query_id=task_id,
                )

            return {
                "status": status,
                "video_url": video_url,
                "progress": result.get(
                    "progress", 100 if status == "succeeded" else 50
                ),
                "raw": result,
            }

    def plan_video_request(self, *, profile, prompt, refs, image_url=None):
        """Profile-driven Agnes video payload plan (no network).

        ``refs`` is the ordered resolved reference list
        ``[{"value", "kind", "required"}]``. Values are normalized via
        :func:`_remote_image_input` up-front so counted bytes equal sent bytes.
        Reference count is enforced only by the verified profile — no
        ``len(refs) > 1`` guess and no call-site truncation.
        """
        from ...services.media_payload import plan_media_payload

        normalized_refs = [
            {**ref, "value": _remote_image_input(ref["value"])}
            for ref in (refs or [])
        ]
        normalized_image = _remote_image_input(image_url) if image_url else None
        extra_params = self.config.extra_params or {}

        def build_payload(values: list[str]) -> dict:
            model = self.config.model or "agnes-video-v2.0"
            payload: dict = {
                "model": model,
                "prompt": prompt,
                # 画布字段按模型能力下发（agnes-video-2.5 拒绝 height/width/frame_rate）
                **agnes_canvas_fields(model),
            }
            if normalized_image:
                payload["image"] = normalized_image
            if values:
                payload["extra_body"] = {"image": list(values)}
            payload["mode"] = agnes_mode(self.config, has_image=bool(normalized_image))
            for key in AGNES_OVERRIDABLE_FIELDS:
                if key in extra_params:
                    payload[key] = extra_params[key]
            return payload

        return plan_media_payload(
            profile, prompt=prompt, refs=normalized_refs, build_payload=build_payload
        )

    async def send_video_request(
        self, *, profile, prompt, refs, image_url=None, client=None
    ):
        """Submit the profile-planned video request sending the exact wire bytes."""
        prepared = self.plan_video_request(
            profile=profile, prompt=prompt, refs=refs, image_url=image_url
        )
        url = f"{self.config.base_url.rstrip('/')}/videos"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        owns_client = client is None
        if owns_client:
            client = httpx.AsyncClient(timeout=120.0)
        try:
            # content=prepared.wire keeps transmitted bytes identical to counted.
            resp = await client.post(url, headers=headers, content=prepared.wire)
            resp.raise_for_status()
            result = resp.json()
        finally:
            if owns_client:
                await client.aclose()
        return {
            "prepared": prepared,
            "task_id": result.get("task_id") or result.get("id") or "",
            "video_id": result.get("video_id") or "",
            "status": "submitted",
            "response": result,
        }


class KlingVideoProvider(BaseAIProvider):
    """Kling AI 视频生成（JWT 鉴权）"""

    def _generate_jwt(self) -> str:
        """生成 Kling API 所需的 JWT token"""
        import jwt as pyjwt
        import time

        ep = self.config.extra_params or {}
        access_key = ep.get("access_key") or self.config.api_key
        secret_key = ep.get("secret_key") or ""
        if not access_key or not secret_key:
            raise RuntimeError(
                "Kling 需要 access_key 和 secret_key，请在 extra_params 中配置"
            )
        now = int(time.time())
        payload = {
            "iss": access_key,
            "exp": now + 1800,
            "nbf": now - 5,
        }
        token = pyjwt.encode(
            payload,
            secret_key,
            algorithm="HS256",
            headers={"alg": "HS256", "typ": "JWT"},
        )
        return token

    def _headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._generate_jwt()}",
        }

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        base = self.config.base_url.rstrip("/")
        if image_url:
            url = f"{base}/v1/videos/image2video"
        else:
            url = f"{base}/v1/videos/text2video"
        headers = self._headers()

        payload: dict = {
            "model": self.config.model or "kling-v2.6-std",
            "prompt": prompt,
        }
        if image_url:
            payload["image_url"] = image_url
        # 从 extra_params 读取可选参数（已合入集中高画质默认）
        ep = merge_quality_defaults(self.config.provider, self.config.extra_params)
        for key in ("duration", "aspect_ratio", "mode", "cfg_score", "seed"):
            if key in ep:
                payload[key] = ep[key]

        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                result = resp.json()
            except httpx.HTTPStatusError as exc:
                raise RuntimeError(_http_error_message(exc, "Kling")) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(f"Kling 视频接口请求失败: {str(exc)[:300]}") from exc

        # Kling 返回 {"code": 0, "message": ..., "data": { "task_id": ..., ... }}
        code = result.get("code", -1)
        if code != 0:
            raise RuntimeError(f"Kling 视频提交失败: {_compact_response(result)}")
        data = result.get("data", {})
        task_id = data.get("task_id", "")
        if not task_id:
            raise RuntimeError(f"Kling 未返回 task_id: {_compact_response(result)}")

        return {
            "task_id": task_id,
            "status": "submitted",
            "raw": result,
        }

    async def check_video_task(self, task_id: str) -> dict:
        url = f"{self.config.base_url.rstrip('/')}/v1/videos/{task_id}"
        headers = self._headers()

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                result = resp.json()
            except httpx.HTTPStatusError as exc:
                failed = _failed_task_from_error_response(exc)
                if failed:
                    return failed
                raise RuntimeError(_http_error_message(exc, "Kling")) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(f"Kling 视频任务查询失败: {str(exc)[:300]}") from exc

        code = result.get("code", -1)
        if code != 0:
            return {"status": "failed", "video_url": None, "progress": 0, "raw": result}

        data = result.get("data", {})
        # Kling task_status: submitted / processing / succeeded / failed
        raw_status = (data.get("task_status") or "").lower()
        status_map = {
            "submitted": "processing",
            "processing": "processing",
            "succeeded": "succeeded",
            "failed": "failed",
        }
        status = status_map.get(raw_status, raw_status)

        video_url = None
        if status == "succeeded":
            task_result = data.get("task_result", {})
            videos = task_result.get("videos", [])
            if videos and isinstance(videos, list):
                video_url = videos[0].get("url", "")

        progress = (
            100 if status == "succeeded" else (50 if status == "processing" else 0)
        )

        return {
            "status": status,
            "video_url": video_url,
            "progress": progress,
            "raw": result,
        }


class JimengVideoProvider(BaseAIProvider):
    """火山引擎 Seedance（即梦）视频生成"""

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        base = self.config.base_url.rstrip("/")
        url = f"{base}/seedance/api/v3/contents/generations/tasks"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

        payload: dict = {
            "model": self.config.model or "doubao-seedance-1-0-lite",
            "content": prompt,
        }
        if image_url:
            payload["image_url"] = image_url
        ep = merge_quality_defaults(self.config.provider, self.config.extra_params)
        for key in ("aspect_ratio", "duration"):
            if key in ep:
                payload[key] = ep[key]

        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                result = resp.json()
            except httpx.HTTPStatusError as exc:
                raise RuntimeError(
                    _http_error_message(exc, "火山引擎(Seedance)")
                ) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(
                    f"火山引擎 Seedance 视频接口请求失败: {str(exc)[:300]}"
                ) from exc

        # 火山引擎返回: { "code": 0, "message": ..., "data": { "task_id": ... } }
        code = result.get("code", -1)
        if code != 0:
            raise RuntimeError(
                f"火山引擎 Seedance 视频提交失败: {_compact_response(result)}"
            )
        data = result.get("data", {})
        task_id = data.get("task_id", "")
        if not task_id:
            raise RuntimeError(
                f"火山引擎 Seedance 未返回 task_id: {_compact_response(result)}"
            )

        return {
            "task_id": task_id,
            "status": "submitted",
            "raw": result,
        }

    async def check_video_task(self, task_id: str) -> dict:
        url = f"{self.config.base_url.rstrip('/')}/seedance/api/v3/contents/generations/tasks/{task_id}"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                result = resp.json()
            except httpx.HTTPStatusError as exc:
                failed = _failed_task_from_error_response(exc)
                if failed:
                    return failed
                raise RuntimeError(
                    _http_error_message(exc, "火山引擎(Seedance)")
                ) from exc
            except httpx.HTTPError as exc:
                raise RuntimeError(
                    f"火山引擎 Seedance 视频任务查询失败: {str(exc)[:300]}"
                ) from exc

        code = result.get("code", -1)
        if code != 0:
            return {"status": "failed", "video_url": None, "progress": 0, "raw": result}

        data = result.get("data", {})
        raw_status = (data.get("status") or "").lower()
        status_map = {
            "running": "processing",
            "succeeded": "succeeded",
            "failed": "failed",
        }
        status = status_map.get(raw_status, "processing")

        video_url = None
        if status == "succeeded":
            video_url = data.get("video_url") or ""
            if not video_url:
                output = data.get("output", {})
                video_url = (
                    output.get("video_url", "") if isinstance(output, dict) else ""
                )

        progress = (
            100 if status == "succeeded" else (50 if status == "processing" else 0)
        )

        return {
            "status": status,
            "video_url": video_url,
            "progress": progress,
            "raw": result,
        }


def get_video_provider(config: AIProviderConfig) -> BaseAIProvider:
    """根据配置选择正确的视频 Provider"""
    if config.provider == "zhipu":
        return ZhipuVideoProvider(config)
    elif config.provider == "minimax":
        return MiniMaxVideoProvider(config)
    elif config.provider == "agnes":
        return AgnesVideoProvider(config)
    elif config.provider == "kling":
        return KlingVideoProvider(config)
    elif config.provider == "jimeng":
        return JimengVideoProvider(config)
    elif config.provider == "aigc2d":
        from .aigc2d import AIGC2DKlingVideoProvider

        return AIGC2DKlingVideoProvider(config)
    elif config.provider == "duoyuanx":
        from .duoyuanx import DuoyuanXVideoProvider

        return DuoyuanXVideoProvider(config)
    elif config.provider == "qwen":
        from .qwen import QwenVideoProvider
        return QwenVideoProvider(config)
    elif config.provider in {"wan3", "wan3-fast", "wan3-batch"}:
        from .wan3 import Wan3VideoProvider
        return Wan3VideoProvider(config)
    else:
        # 默认用智谱格式
        return ZhipuVideoProvider(config)
