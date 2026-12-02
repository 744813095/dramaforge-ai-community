"""Profile-driven media payload planner (P0-C §3.3 planner row, §6.3, §7.2).

``X = max_request_body_bytes``, ``Y = max_single_wire_bytes`` and
``Z = max_reference_images`` are *only* ever read from a verified
:class:`ProviderCapabilityProfile`. This module is the single place that turns
compiled prompt + resolved references into the exact wire bytes a provider is
allowed to send. Providers must transmit :attr:`PreparedMediaPayload.wire`
byte-for-byte; the serialized bytes and the counted bytes are identical.

No repository defaults for X/Y/Z, no ``[:4]``/``[:5]`` truncation guesses: an
overflow of a *required* reference fails closed before any transport, while an
*optional* reference is dropped with an auditable reason.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

from .character_guard import GuardError


# --------------------------------------------------------------------------- #
# Planner error domain (§7.2 C04xxx). transport = 0 for every one of these.
# --------------------------------------------------------------------------- #
class CapabilityProfileRequired(GuardError):
    code = "CAPABILITY_PROFILE_REQUIRED"
    status_code = 503
    retryable = False


class DataUriUnsupported(GuardError):
    code = "DATA_URI_UNSUPPORTED"
    status_code = 503
    retryable = False


class ReferenceCountExceeded(GuardError):
    code = "REFERENCE_COUNT_EXCEEDED"
    status_code = 422
    retryable = False


class ReferenceItemTooLarge(GuardError):
    code = "REFERENCE_ITEM_TOO_LARGE"
    status_code = 422
    retryable = False


class ReferencePayloadTooLarge(GuardError):
    code = "REFERENCE_PAYLOAD_TOO_LARGE"
    status_code = 422
    retryable = False


class CapabilityUnsupported(GuardError):
    code = "CAPABILITY_UNSUPPORTED"
    status_code = 503
    retryable = False


# Canonical JSON serialization: the counted bytes MUST equal the wire bytes.
def _serialize(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def _item_wire_bytes(value: str) -> int:
    # The reference travels as a JSON string element; count it the same way.
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _is_data_uri(value: str) -> bool:
    return isinstance(value, str) and value.startswith("data:")


@dataclass
class PlannedRef:
    position: int
    value: str
    kind: str
    required: bool
    wire_bytes: int
    disposition: str  # kept / dropped
    drop_reason: Optional[str] = None

    def summary(self) -> dict:
        # Never echo the raw value (may be a data URI / signed URL).
        return {
            "position": self.position,
            "kind": self.kind,
            "required": self.required,
            "wire_bytes": self.wire_bytes,
            "disposition": self.disposition,
            "drop_reason": self.drop_reason,
        }


@dataclass
class PreparedMediaPayload:
    profile_version: str
    payload: dict
    wire: bytes
    request_sha256: str
    reference_values: list[str]
    total_wire_bytes: int
    kept: list[PlannedRef] = field(default_factory=list)
    dropped: list[PlannedRef] = field(default_factory=list)

    @property
    def single_wire_bytes(self) -> list[int]:
        return [ref.wire_bytes for ref in self.kept]

    def kept_summary(self) -> list[dict]:
        return [ref.summary() for ref in self.kept]

    def dropped_summary(self) -> list[dict]:
        return [ref.summary() for ref in self.dropped]


def plan_media_payload(
    profile,
    *,
    prompt: str,
    refs: Sequence[dict],
    build_payload: Callable[[list[str]], dict],
) -> PreparedMediaPayload:
    """Plan the exact wire body for one identity-aware provider request.

    ``profile`` is a verified :class:`ProviderCapabilityProfile` (duck-typed).
    ``refs`` is an ordered list of ``{"value", "kind"("url"|"data_uri"|
    "upload"|...), "required": bool}`` dicts. ``build_payload`` receives the kept
    reference values (in order) and returns the full request body dict; the
    planner serializes that dict once and treats those bytes as the wire.
    """
    if profile is None or getattr(profile, "status", None) != "verified":
        raise CapabilityProfileRequired(
            "identity-critical 调用需要 verified capability profile",
            details={"reason": "no_verified_profile"},
        )

    z = int(getattr(profile, "max_reference_images", 0) or 0)
    y = int(getattr(profile, "max_single_wire_bytes"))
    x = int(getattr(profile, "max_request_body_bytes"))
    accepts_refs = bool(getattr(profile, "accepts_reference_images", False))
    accepts_data_uri = bool(getattr(profile, "accepts_data_uri", False))
    version = str(getattr(profile, "version", ""))

    normalized: list[dict] = []
    for position, ref in enumerate(refs or []):
        value = ref["value"]
        kind = ref.get("kind") or ("data_uri" if _is_data_uri(value) else "url")
        required = bool(ref.get("required", False))
        normalized.append(
            {
                "position": position,
                "value": value,
                "kind": kind,
                "required": required,
                "wire_bytes": _item_wire_bytes(value),
            }
        )

    required_refs = [r for r in normalized if r["required"]]
    optional_refs = [r for r in normalized if not r["required"]]

    if normalized and not accepts_refs:
        # A shot carrying identity refs against a profile that does not accept
        # references is a hard contract mismatch — never silently drop identity.
        if required_refs:
            raise CapabilityUnsupported(
                "profile 不接受 reference images，但存在 required identity refs",
                details={"combined_input_mode": getattr(profile, "combined_input_mode", None)},
            )

    # Required data URIs against a profile that only accepts URLs fail closed.
    for r in required_refs:
        if r["kind"] == "data_uri" and not accepts_data_uri:
            raise DataUriUnsupported(
                "profile 不支持 data URI，但 required reference 为 data URI",
                details={"position": r["position"]},
            )

    if len(required_refs) > z:
        raise ReferenceCountExceeded(
            f"required reference 数量 {len(required_refs)} 超过 profile Z={z}",
            details={"required": len(required_refs), "max_reference_images": z},
        )

    for r in required_refs:
        if r["wire_bytes"] > y:
            raise ReferenceItemTooLarge(
                f"required reference 单项 {r['wire_bytes']}B 超过 profile Y={y}",
                details={"position": r["position"], "max_single_wire_bytes": y},
            )

    kept: list[PlannedRef] = []
    dropped: list[PlannedRef] = []
    for r in required_refs:
        kept.append(
            PlannedRef(
                position=r["position"], value=r["value"], kind=r["kind"],
                required=True, wire_bytes=r["wire_bytes"], disposition="kept",
            )
        )

    for r in optional_refs:
        planned = PlannedRef(
            position=r["position"], value=r["value"], kind=r["kind"],
            required=False, wire_bytes=r["wire_bytes"], disposition="kept",
        )
        if r["kind"] == "data_uri" and not accepts_data_uri:
            planned.disposition = "dropped"
            planned.drop_reason = "data_uri_unsupported"
        elif not accepts_refs:
            planned.disposition = "dropped"
            planned.drop_reason = "references_unsupported"
        elif r["wire_bytes"] > y:
            planned.disposition = "dropped"
            planned.drop_reason = "item_too_large"
        elif len(kept) >= z:
            planned.disposition = "dropped"
            planned.drop_reason = "over_max_references"
        if planned.disposition == "kept":
            kept.append(planned)
        else:
            dropped.append(planned)

    reference_values = [ref.value for ref in kept]
    payload = build_payload(reference_values)
    wire = _serialize(payload)
    total = len(wire)
    if total > x:
        raise ReferencePayloadTooLarge(
            f"exact full wire {total}B 超过 profile X={x}",
            details={"total_wire_bytes": total, "max_request_body_bytes": x},
        )

    return PreparedMediaPayload(
        profile_version=version,
        payload=payload,
        wire=wire,
        request_sha256=hashlib.sha256(wire).hexdigest(),
        reference_values=reference_values,
        total_wire_bytes=total,
        kept=kept,
        dropped=dropped,
    )


__all__ = [
    "PreparedMediaPayload",
    "PlannedRef",
    "plan_media_payload",
    "CapabilityProfileRequired",
    "DataUriUnsupported",
    "ReferenceCountExceeded",
    "ReferenceItemTooLarge",
    "ReferencePayloadTooLarge",
    "CapabilityUnsupported",
]
