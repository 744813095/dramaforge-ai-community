"""Traceable paid multimodal visual review through an exact routed provider."""

from __future__ import annotations

import base64
import hashlib
import inspect
import io
import json
import math
import warnings
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select

from ...config import get_settings
from ...models.task import AIConfig
from .provider_router import ProviderRequest


_MAX_IMAGES = 12
_MAX_IMAGE_EDGE = 1536
_MAX_SOURCE_PIXELS = 40_000_000
_JPEG_QUALITY = 85
_SCHEMA_VERSION = "visual-review-result-v1"
_PROMPT_VERSION = "visual-review-prompt-v1"
_SYSTEM_PROMPT = """You are a strict visual quality reviewer.
Apply the supplied rubric to the images in their listed order. Return exactly one JSON
object and no markdown or commentary. The object must contain all four required fields:
score (number from 0 through 100), checks (object whose every value is from 0 through
100), issues (array), and summary (string). Each issue must contain code, severity
(info, warning, or blocking), message, optional time_range [start, end] with non-negative
ordered values, and optional evidence object. Routing tier and provider metadata are
selection evidence only and must never influence the review score."""


class VisualReviewError(RuntimeError):
    """Stable, sanitized failure raised instead of an optimistic review result."""

    _CODES = frozenset(
        {
            "invalid_request",
            "route_error",
            "route_mismatch",
            "provider_config",
            "media_missing",
            "unsupported_media",
            "http_error",
            "invalid_envelope",
            "invalid_json",
            "invalid_payload",
        }
    )

    def __init__(self, code: str, message: str):
        stable_code = code if code in self._CODES else "invalid_request"
        self.code = stable_code
        super().__init__(f"vision_review.{stable_code}: {message}")


def _bounded_number(value: Any, field_name: str) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0 or parsed > 100:
        raise ValueError(f"{field_name} must be between 0 and 100")
    return value


class VisualReviewIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, strict=True)
    severity: Literal["info", "warning", "blocking"]
    message: str = Field(min_length=1, strict=True)
    time_range: Optional[Tuple[float, float]] = None
    evidence: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("time_range", mode="before")
    @classmethod
    def _validate_time_range(cls, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("time_range must contain exactly two numbers")
        start, end = value
        for item in (start, end):
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError("time_range values must be numbers")
            if not math.isfinite(float(item)):
                raise ValueError("time_range values must be finite")
        if float(start) < 0 or float(end) < 0:
            raise ValueError("time_range values must be non-negative")
        if float(start) > float(end):
            raise ValueError("time_range start must not exceed end")
        return (float(start), float(end))


class _ReviewPayloadFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    score: float = Field(ge=0, le=100)
    checks: Dict[str, float]
    issues: List[VisualReviewIssue]
    summary: str = Field(min_length=1, strict=True)

    @field_validator("score", mode="before")
    @classmethod
    def _validate_score(cls, value: Any) -> Any:
        return _bounded_number(value, "score")

    @field_validator("checks", mode="before")
    @classmethod
    def _validate_checks(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            raise ValueError("checks must be an object")
        for key, check in value.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("check names must be non-empty strings")
            _bounded_number(check, f"check {key}")
        return value


class _ProviderReviewPayload(_ReviewPayloadFields):
    """The only accepted provider-authored JSON object."""


class VisualReviewResult(_ReviewPayloadFields):
    provider_config_id: int = Field(ge=1, strict=True)
    model: str = Field(min_length=1, strict=True)
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    raw_response_hash: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)
    estimated_cost: float = Field(ge=0)

    @field_validator("estimated_cost", mode="before")
    @classmethod
    def _validate_estimated_cost(cls, value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("estimated_cost must be a number")
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0:
            raise ValueError("estimated_cost must be finite and non-negative")
        return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _valid_https_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        parsed.port
    except (TypeError, ValueError):
        return False
    return bool(
        parsed.scheme.casefold() == "https"
        and parsed.hostname
        and parsed.username is None
        and parsed.password is None
    )


def _decode_storage_path(path: str) -> str:
    decoded = path
    for _ in range(4):
        next_value = unquote(decoded)
        if next_value == decoded:
            return decoded
        decoded = next_value
    return decoded


def _resolve_storage_image(source: str) -> Path:
    parsed = urlsplit(source)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        raise VisualReviewError(
            "unsupported_media", "local media must be a plain /storage/ path"
        )

    decoded_path = _decode_storage_path(parsed.path)
    if not decoded_path.startswith("/storage/") or "\\" in decoded_path:
        raise VisualReviewError(
            "unsupported_media", "only safe /storage/ local media is supported"
        )
    relative_text = decoded_path[len("/storage/") :]
    relative = Path(relative_text)
    if (
        not relative_text
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise VisualReviewError("unsupported_media", "unsafe storage media path")

    try:
        root = Path(get_settings().storage_path).resolve()
        candidate = (root / relative).resolve()
        candidate.relative_to(root)
        exists = candidate.exists()
        is_file = candidate.is_file() if exists else False
    except (OSError, RuntimeError, TypeError, ValueError):
        raise VisualReviewError(
            "unsupported_media", "storage media path cannot be resolved safely"
        ) from None
    if not exists:
        raise VisualReviewError("media_missing", "local review media does not exist")
    if not is_file:
        raise VisualReviewError("unsupported_media", "local review media is not a file")
    return candidate


def _jpeg_data_url(path: Path) -> Tuple[str, str]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as opened:
                width, height = opened.size
                if width <= 0 or height <= 0 or width * height > _MAX_SOURCE_PIXELS:
                    raise ValueError("source image exceeds the safe pixel ceiling")
                opened.load()
                oriented = ImageOps.exif_transpose(opened)
                rgb = oriented.convert("RGB")
                if max(rgb.size) > _MAX_IMAGE_EDGE:
                    rgb.thumbnail(
                        (_MAX_IMAGE_EDGE, _MAX_IMAGE_EDGE),
                        resample=Image.Resampling.LANCZOS,
                    )
                buffer = io.BytesIO()
                rgb.save(buffer, format="JPEG", quality=_JPEG_QUALITY)
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
    ):
        raise VisualReviewError(
            "unsupported_media", "local review media is not a readable image"
        ) from None

    jpeg_bytes = buffer.getvalue()
    encoded = base64.b64encode(jpeg_bytes).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}", _sha256_bytes(jpeg_bytes)


def _prepare_images(image_urls: List[str]) -> Tuple[List[str], List[Dict[str, str]]]:
    prepared = []
    fingerprints = []
    for source in image_urls:
        if not isinstance(source, str) or not source or source != source.strip():
            raise VisualReviewError(
                "invalid_request", "image_urls must contain non-empty strings"
            )
        try:
            parsed = urlsplit(source)
        except ValueError:
            raise VisualReviewError(
                "unsupported_media", "remote media URL is malformed"
            ) from None
        if parsed.scheme.casefold() == "https":
            if not _valid_https_url(source):
                raise VisualReviewError(
                    "unsupported_media", "remote media must be a valid HTTPS URL"
                )
            prepared.append(source)
            fingerprints.append(
                {
                    "kind": "remote_https",
                    "url_sha256": _sha256_bytes(source.encode("utf-8")),
                }
            )
            continue
        if source.startswith("/storage/"):
            data_url, jpeg_hash = _jpeg_data_url(_resolve_storage_image(source))
            prepared.append(data_url)
            fingerprints.append(
                {"kind": "local_jpeg", "jpeg_sha256": jpeg_hash}
            )
            continue
        raise VisualReviewError(
            "unsupported_media",
            "media must be a safe /storage/ image or valid HTTPS URL",
        )
    return prepared, fingerprints


def _provider_endpoint(config: AIConfig) -> str:
    endpoint = config.endpoint.strip() if isinstance(config.endpoint, str) else ""
    base_url = config.base_url.strip() if isinstance(config.base_url, str) else ""
    if endpoint:
        try:
            parsed_endpoint = urlsplit(endpoint)
        except ValueError:
            raise VisualReviewError(
                "provider_config", "provider endpoint must be valid HTTPS"
            ) from None
        if parsed_endpoint.scheme or parsed_endpoint.netloc:
            resolved = endpoint
        else:
            try:
                parsed_base = urlsplit(base_url)
            except ValueError:
                raise VisualReviewError(
                    "provider_config", "provider base URL must be valid HTTPS"
                ) from None
            if (
                not _valid_https_url(base_url)
                or parsed_base.query
                or parsed_base.fragment
            ):
                raise VisualReviewError(
                    "provider_config", "provider base URL must be valid HTTPS"
                )
            resolved = urljoin(f"{base_url.rstrip('/')}/", endpoint)
    else:
        try:
            parsed_base = urlsplit(base_url)
        except ValueError:
            raise VisualReviewError(
                "provider_config", "provider base URL must be valid HTTPS"
            ) from None
        if (
            not _valid_https_url(base_url)
            or parsed_base.query
            or parsed_base.fragment
        ):
            raise VisualReviewError(
                "provider_config", "provider base URL must be valid HTTPS"
            )
        resolved = f"{base_url.rstrip('/')}/chat/completions"

    if not _valid_https_url(resolved) or urlsplit(resolved).fragment:
        raise VisualReviewError(
            "provider_config", "provider endpoint must be valid HTTPS"
        )
    return resolved


def _raw_response_bytes(response: Any, envelope: Dict[str, Any]) -> bytes:
    raw_content = getattr(response, "content", None)
    if isinstance(raw_content, bytes):
        return raw_content
    if isinstance(raw_content, str):
        return raw_content.encode("utf-8")
    raw_text = getattr(response, "text", None)
    if isinstance(raw_text, str):
        return raw_text.encode("utf-8")
    try:
        return _canonical_json(envelope).encode("utf-8")
    except (TypeError, ValueError):
        raise VisualReviewError(
            "invalid_envelope", "provider response envelope is not canonical JSON"
        ) from None


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


class VisualReviewClient:
    """Review images without falling back from the exact paid routed config."""

    def __init__(self, router: Any, http_client: Optional[Any] = None):
        self.router = router
        self.http_client = http_client

    async def _route(self, domain: str) -> Any:
        request = ProviderRequest(
            service_type="vision_review",
            domain=domain,
            required_capabilities=["multimodal_json"],
            quality_tier="premium",
        )
        try:
            return await self.router.route(request)
        except Exception:
            raise VisualReviewError(
                "route_error", "paid multimodal provider routing failed"
            ) from None

    async def _exact_config(self, decision: Any) -> AIConfig:
        config_id = getattr(decision, "config_id", None)
        if isinstance(config_id, bool) or not isinstance(config_id, int):
            raise VisualReviewError(
                "route_mismatch", "route decision has an invalid configuration ID"
            )
        db = getattr(self.router, "db", None)
        if db is None:
            raise VisualReviewError(
                "provider_config", "router cannot load the selected configuration"
            )
        try:
            result = await db.execute(select(AIConfig).where(AIConfig.id == config_id))
            config = result.scalar_one_or_none()
        except Exception:
            raise VisualReviewError(
                "provider_config", "selected provider configuration could not be loaded"
            ) from None
        if config is None:
            raise VisualReviewError(
                "provider_config", "selected provider configuration does not exist"
            )

        decision_model = getattr(decision, "model", None)
        decision_provider = getattr(decision, "provider", None)
        if (
            config.id != config_id
            or config.service_type != "vision_review"
            or config.model != decision_model
            or config.provider != decision_provider
        ):
            raise VisualReviewError(
                "route_mismatch", "route decision does not match the selected configuration"
            )
        if not isinstance(config.model, str) or not config.model.strip():
            raise VisualReviewError(
                "provider_config", "selected provider configuration has no model"
            )
        if not isinstance(config.api_key, str) or not config.api_key.strip():
            raise VisualReviewError(
                "provider_config", "selected provider configuration has no API key"
            )
        estimated_cost = getattr(decision, "estimated_cost", None)
        if (
            isinstance(estimated_cost, bool)
            or not isinstance(estimated_cost, (int, float))
            or not math.isfinite(float(estimated_cost))
            or float(estimated_cost) < 0
        ):
            raise VisualReviewError(
                "route_mismatch", "route decision has invalid cost evidence"
            )
        return config

    async def _post(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
    ) -> Any:
        try:
            if self.http_client is not None:
                return await self.http_client.post(
                    url,
                    headers=headers,
                    json=payload,
                )
            async with httpx.AsyncClient(timeout=120.0) as client:
                return await client.post(url, headers=headers, json=payload)
        except Exception:
            raise VisualReviewError(
                "http_error", "provider request transport failed"
            ) from None

    async def review(
        self,
        image_urls: List[str],
        rubric: Dict[str, Any],
        context: Dict[str, Any],
    ) -> VisualReviewResult:
        if not isinstance(image_urls, (list, tuple)) or not (
            1 <= len(image_urls) <= _MAX_IMAGES
        ):
            raise VisualReviewError(
                "invalid_request", f"image_urls must contain 1 to {_MAX_IMAGES} items"
            )
        if not isinstance(rubric, dict) or not isinstance(context, dict):
            raise VisualReviewError(
                "invalid_request", "rubric and context must be JSON objects"
            )
        try:
            rubric_json = _canonical_json(rubric)
            context_json = _canonical_json(context)
        except (TypeError, ValueError):
            raise VisualReviewError(
                "invalid_request", "rubric and context must be canonical JSON"
            ) from None

        rubric_snapshot = json.loads(rubric_json)
        context_snapshot = json.loads(context_json)

        domain_value = context_snapshot.get("domain", "shared")
        if not isinstance(domain_value, str) or not domain_value.strip():
            raise VisualReviewError(
                "invalid_request", "context domain must be a non-empty string"
            )
        domain = domain_value.strip().casefold()

        prepared_images, image_fingerprints = _prepare_images(list(image_urls))
        decision = await self._route(domain)
        config = await self._exact_config(decision)
        endpoint = _provider_endpoint(config)

        fingerprint_payload = {
            "schema_version": _SCHEMA_VERSION,
            "prompt_version": _PROMPT_VERSION,
            "provider_config_id": decision.config_id,
            "model": decision.model,
            "rubric": rubric_snapshot,
            "context": context_snapshot,
            "images": image_fingerprints,
        }
        request_fingerprint = _sha256_bytes(
            _canonical_json(fingerprint_payload).encode("utf-8")
        )

        user_content = [
            {
                "type": "text",
                "text": (
                    "Review the following images in order. "
                    f"Context JSON: {context_json}"
                ),
            }
        ]
        user_content.extend(
            {"type": "image_url", "image_url": {"url": image_url}}
            for image_url in prepared_images
        )
        payload = {
            "model": decision.model,
            "messages": [
                {
                    "role": "system",
                    "content": f"{_SYSTEM_PROMPT}\nRubric JSON: {rubric_json}",
                },
                {"role": "user", "content": user_content},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }
        response = await self._post(endpoint, headers, payload)
        status_code = getattr(response, "status_code", None)
        if (
            isinstance(status_code, bool)
            or not isinstance(status_code, int)
            or status_code < 200
            or status_code >= 300
        ):
            status_text = str(status_code) if isinstance(status_code, int) else "unknown"
            raise VisualReviewError(
                "http_error", f"provider returned HTTP status {status_text}"
            )

        try:
            envelope = response.json()
            if inspect.isawaitable(envelope):
                envelope = await envelope
        except Exception:
            raise VisualReviewError(
                "invalid_envelope", "provider response is not a JSON envelope"
            ) from None
        if not isinstance(envelope, dict):
            raise VisualReviewError(
                "invalid_envelope", "provider response envelope must be an object"
            )
        raw_response_hash = _sha256_bytes(_raw_response_bytes(response, envelope))

        choices = envelope.get("choices")
        if not isinstance(choices, list) or not choices:
            raise VisualReviewError(
                "invalid_envelope", "provider response has no choices"
            )
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise VisualReviewError(
                "invalid_envelope", "provider response choice must be an object"
            )
        message = first_choice.get("message")
        if not isinstance(message, dict) or "content" not in message:
            raise VisualReviewError(
                "invalid_envelope", "provider response message content is missing"
            )
        content = message.get("content")
        if not isinstance(content, str):
            raise VisualReviewError(
                "invalid_envelope", "provider response message content must be text"
            )

        try:
            provider_payload = json.loads(
                content,
                parse_constant=_reject_json_constant,
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            raise VisualReviewError(
                "invalid_json", "provider message content is not pure JSON"
            ) from None
        if not isinstance(provider_payload, dict):
            raise VisualReviewError(
                "invalid_json", "provider message content must be one JSON object"
            )
        try:
            parsed = _ProviderReviewPayload.model_validate(provider_payload)
        except ValidationError:
            raise VisualReviewError(
                "invalid_payload", "provider review payload violates the contract"
            ) from None

        return VisualReviewResult(
            score=parsed.score,
            checks=parsed.checks,
            issues=parsed.issues,
            summary=parsed.summary,
            provider_config_id=decision.config_id,
            model=decision.model,
            request_fingerprint=request_fingerprint,
            raw_response_hash=raw_response_hash,
            estimated_cost=decision.estimated_cost,
        )
