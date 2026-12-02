"""Shared public scrubber for task payloads and events.

Import-safe: no FastAPI / ORM dependencies.
"""
from __future__ import annotations

from typing import Any

# Keys that must never appear anywhere in a public task payload / event context.
FORBIDDEN_KEY_SUBSTRINGS = (
    "embedding",
    "vector",
    "blob",
    "base64",
    "lease_token",
    "token",
    "api_key",
    "apikey",
    "secret",
    "password",
    "prompt",
    "data_uri",
    "authorization",
)


def _looks_like_data_uri(value: str) -> bool:
    return value.startswith("data:")


def scrub_public(value: Any) -> Any:
    """Recursively drop forbidden keys / data URIs from a public payload."""
    if isinstance(value, dict):
        cleaned: dict = {}
        for key, val in value.items():
            lowered = str(key).lower()
            if any(bad in lowered for bad in FORBIDDEN_KEY_SUBSTRINGS):
                continue
            cleaned[key] = scrub_public(val)
        return cleaned
    if isinstance(value, list):
        return [scrub_public(v) for v in value]
    if isinstance(value, str) and _looks_like_data_uri(value):
        return "[redacted-data-uri]"
    return value


__all__ = [
    "FORBIDDEN_KEY_SUBSTRINGS",
    "scrub_public",
]
