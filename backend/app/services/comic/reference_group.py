"""角色参考组的归一化、完整性校验与安全 URL 规则。"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Iterable, Optional
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, ConfigDict, Field, StrictStr, computed_field, field_validator


PRINCIPAL_ROLE_TYPES = frozenset({"protagonist", "antagonist", "supporting"})
_MAX_URL_DECODE_PASSES = 5
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _has_control_characters(value: str) -> bool:
    return any(ord(character) < 32 or 127 <= ord(character) <= 159 for character in value)


def _fully_decode_url(value: str) -> str:
    current = value
    for _ in range(_MAX_URL_DECODE_PASSES):
        try:
            decoded = unquote(current, errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError("参考图 URL 包含无效编码") from exc
        if decoded == current:
            return current
        current = decoded
    try:
        if unquote(current, errors="strict") == current:
            return current
    except UnicodeDecodeError as exc:
        raise ValueError("参考图 URL 包含无效编码") from exc
    raise ValueError("参考图 URL 编码层级过深")


def _has_traversal_segment(path: str) -> bool:
    return any(segment in {".", ".."} for segment in path.split("/"))


def _validate_https_hostname(parsed: Any) -> None:
    raw_netloc = parsed.netloc
    if (
        not raw_netloc
        or any(character.isspace() for character in raw_netloc)
        or _has_control_characters(raw_netloc)
        or "%" in raw_netloc
        or "\\" in raw_netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("HTTPS 参考图 URL 必须包含有效主机名")
    try:
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ValueError("HTTPS 参考图 URL 无效") from exc
    if not hostname:
        raise ValueError("HTTPS 参考图 URL 必须包含有效主机名")
    if raw_netloc.endswith(":"):
        raise ValueError("HTTPS 参考图 URL 端口无效")

    try:
        ip_address = ipaddress.ip_address(hostname)
    except ValueError:
        if raw_netloc.startswith("["):
            raise ValueError("HTTPS 参考图 URL IPv6 地址无效")
    else:
        if raw_netloc.startswith("[") and ip_address.version != 6:
            raise ValueError("HTTPS 参考图 URL 方括号仅支持 IPv6 地址")
        return

    if re.fullmatch(r"[0-9.]+", hostname):
        raise ValueError("HTTPS 参考图 URL IP 地址无效")
    if ":" in hostname:
        raise ValueError("HTTPS 参考图 URL 主机名无效")
    dns_name = hostname[:-1] if hostname.endswith(".") else hostname
    try:
        ascii_name = dns_name.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("HTTPS 参考图 URL 主机名无效") from exc
    if (
        not ascii_name
        or len(ascii_name) > 253
        or any(not _DNS_LABEL_RE.fullmatch(label) for label in ascii_name.split("."))
    ):
        raise ValueError("HTTPS 参考图 URL 主机名无效")


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if _has_control_characters(value):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned


def normalize_reference_url(value: str, *, allow_empty: bool = True) -> str | None:
    """Return a canonical supported image URL or raise ``ValueError``."""

    if not isinstance(value, str):
        raise ValueError("参考图 URL 必须是字符串")
    if _has_control_characters(value):
        raise ValueError("参考图 URL 不能包含控制字符")
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return None
        raise ValueError("参考图 URL 不能为空")
    if any(character.isspace() for character in cleaned):
        raise ValueError("参考图 URL 不能包含空白字符")
    if _PERCENT_ESCAPE_RE.search(cleaned):
        raise ValueError("参考图 URL 包含无效百分号编码")
    fully_decoded = _fully_decode_url(cleaned)
    if _has_control_characters(fully_decoded):
        raise ValueError("参考图 URL 不能包含控制字符")
    if "\\" in cleaned or "\\" in fully_decoded:
        raise ValueError("参考图 URL 不能包含反斜杠")
    if cleaned.startswith("//"):
        raise ValueError("参考图 URL 不能使用协议相对地址")

    try:
        parsed = urlparse(cleaned)
        decoded_parsed = urlparse(fully_decoded)
    except ValueError as exc:
        raise ValueError("参考图 URL 无效") from exc
    if _has_traversal_segment(parsed.path) or _has_traversal_segment(decoded_parsed.path):
        raise ValueError("参考图 URL 不能包含路径穿越段")

    if cleaned.startswith("/storage/"):
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("存储 URL 不能包含协议、查询参数或片段")
        if (
            parsed.path != cleaned
            or not parsed.path.removeprefix("/storage/")
            or "%" in parsed.path
        ):
            raise ValueError("存储 URL 必须是规范的 /storage/... 路径")
        return cleaned

    if parsed.scheme != "https":
        raise ValueError("参考图 URL 仅支持 /storage/... 或 HTTPS")
    _validate_https_hostname(parsed)
    return cleaned


def _clean_stored_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalize_reference_url(value)
    except ValueError:
        return None


def _clean_url_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, str] = {}
    for raw_key, raw_url in value.items():
        key = _clean_text(raw_key)
        url = _clean_stored_url(raw_url)
        if key and url:
            normalized[key] = url
    return normalized


class CharacterReferenceGroup(BaseModel):
    character_id: int
    character_name: str
    role_type: str
    front: Optional[str] = None
    left_profile: Optional[str] = None
    right_profile: Optional[str] = None
    expressions: dict[str, str] = Field(default_factory=dict)
    outfits: dict[str, str] = Field(default_factory=dict)
    identity_prompt: str = ""
    missing: list[str] = Field(default_factory=list)
    ready: bool = False

    @computed_field
    @property
    def ordered_urls(self) -> list[str]:
        values = [self.front, self.left_profile, self.right_profile]
        values.extend(self.expressions[key] for key in sorted(self.expressions))
        values.extend(self.outfits[key] for key in sorted(self.outfits))
        return list(dict.fromkeys(value for value in values if value))


class ProjectReferenceGroupValidation(BaseModel):
    ready: bool
    missing_character_ids: list[int] = Field(default_factory=list)
    groups: list[CharacterReferenceGroup] = Field(default_factory=list)


class CharacterReferenceGroupUpdate(BaseModel):
    """Editable fields accepted by the reference-group endpoint."""

    model_config = ConfigDict(extra="forbid")

    front: Optional[StrictStr] = None
    left_profile: Optional[StrictStr] = None
    right_profile: Optional[StrictStr] = None
    expressions: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    outfits: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    identity_prompt: Optional[StrictStr] = ""

    @field_validator("front", "left_profile", "right_profile")
    @classmethod
    def validate_url_slot(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_reference_url(value)

    @field_validator("expressions", "outfits")
    @classmethod
    def validate_url_map(cls, value: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for raw_key, raw_url in value.items():
            key = _clean_text(raw_key)
            url = normalize_reference_url(raw_url)
            if key and url:
                normalized[key] = url
        return normalized

    @field_validator("identity_prompt")
    @classmethod
    def validate_identity_prompt(cls, value: str | None) -> str:
        if value is None:
            return ""
        if _has_control_characters(value):
            raise ValueError("身份提示词不能包含控制字符")
        cleaned = value.strip()
        return cleaned

    def stored_structure(self, existing: Any = None) -> dict[str, Any]:
        raw = existing if isinstance(existing, dict) else {}
        stored: dict[str, Any] = {
            "front": _clean_stored_url(raw.get("front")),
            "left_profile": _clean_stored_url(raw.get("left_profile")),
            "right_profile": _clean_stored_url(raw.get("right_profile")),
            "expressions": _clean_url_map(raw.get("expressions")),
            "outfits": _clean_url_map(raw.get("outfits")),
            "identity_prompt": _clean_text(raw.get("identity_prompt")) or "",
        }
        supplied = self.model_fields_set
        for field_name in ("front", "left_profile", "right_profile", "identity_prompt"):
            if field_name in supplied:
                value = getattr(self, field_name)
                stored[field_name] = (value or "") if field_name == "identity_prompt" else value
        for field_name in ("expressions", "outfits"):
            if field_name in supplied:
                stored[field_name] = dict(getattr(self, field_name))
        return stored


def build_reference_group(character: Any) -> CharacterReferenceGroup:
    role_type = (_clean_text(getattr(character, "role_type", None)) or "minor").lower()
    raw = getattr(character, "reference_images", None)
    references = raw if isinstance(raw, dict) else {}
    front = _clean_stored_url(references.get("front"))
    if not front:
        front = _clean_stored_url(getattr(character, "image_url", None))
    left_profile = _clean_stored_url(references.get("left_profile"))
    right_profile = _clean_stored_url(references.get("right_profile"))
    expressions = _clean_url_map(references.get("expressions"))
    outfits = _clean_url_map(references.get("outfits"))
    identity_prompt = _clean_text(references.get("identity_prompt")) or ""

    missing: list[str] = []
    if not front:
        missing.append("front")
    if role_type in PRINCIPAL_ROLE_TYPES:
        if not left_profile:
            missing.append("left_profile")
        if not right_profile:
            missing.append("right_profile")
        if not expressions.get("neutral"):
            missing.append("expressions.neutral")
        if len(expressions) < 2:
            missing.append("expressions.count")
        if not outfits.get("primary"):
            missing.append("outfits.primary")

    return CharacterReferenceGroup(
        character_id=int(getattr(character, "id")),
        character_name=_clean_text(getattr(character, "name", None)) or "",
        role_type=role_type,
        front=front,
        left_profile=left_profile,
        right_profile=right_profile,
        expressions=expressions,
        outfits=outfits,
        identity_prompt=identity_prompt,
        missing=missing,
        ready=not missing,
    )


def validate_project_reference_groups(
    characters: Iterable[Any],
) -> ProjectReferenceGroupValidation:
    groups = [build_reference_group(character) for character in characters]
    missing_character_ids = [group.character_id for group in groups if not group.ready]
    return ProjectReferenceGroupValidation(
        ready=not missing_character_ids,
        missing_character_ids=missing_character_ids,
        groups=groups,
    )
