"""View-level face presence for front/face45 accept + lock gates.

State machine (architecture §4.5):
  unchecked → (check) → detected | no_face | unavailable

HTTP lock/confirm must not load InsightFace; this runs in the sheet worker
(and a lightweight unchecked backfill tick). Detector missing → ``unavailable``
(explicit degrade; accept/lock allowed). Face expected but missing → ``no_face``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Protocol

from ...config import STORAGE_DIR
from .bridge import get_working_embedder

FacePresenceResult = Literal["detected", "no_face", "unavailable"]
FACE_GATED_VIEW_TYPES = ("front", "face45")
FACE_PRESENCE_ACTIVE_STATES = ("candidate", "accepted")


class FacePresenceDetector(Protocol):
    """Minimal face check: embedding present ⇒ face found."""

    def embed(self, path: str): ...


def storage_url_to_path(url: Optional[str]) -> Optional[Path]:
    if not url or not str(url).startswith("/storage/"):
        return None
    return STORAGE_DIR / str(url)[len("/storage/") :]


def detect_face_presence(
    path: str | Path,
    *,
    embedder: Optional[FacePresenceDetector] = None,
) -> FacePresenceResult:
    """Return presence for a local image path.

    ``embedder=None`` tries the process default InsightFace embedder; if that is
    unavailable or raises, status is ``unavailable`` (not ``no_face``).
    """
    file_path = Path(path)
    if not file_path.is_file():
        return "unavailable"
    detector: Optional[FacePresenceDetector] = embedder
    if detector is None:
        detector = get_working_embedder()
    if detector is None:
        return "unavailable"
    try:
        vec = detector.embed(str(file_path))
    except Exception:
        return "unavailable"
    return "detected" if vec is not None else "no_face"


def resolve_view_face_presence(
    url: Optional[str],
    *,
    view_type: str,
    embedder: Optional[FacePresenceDetector] = None,
) -> str:
    """Gated views get a real status; side/back stay ``unchecked``."""
    if view_type not in FACE_GATED_VIEW_TYPES:
        return "unchecked"
    path = storage_url_to_path(url)
    if path is None:
        return "unavailable"
    return detect_face_presence(path, embedder=embedder)


def apply_face_presence_status(
    view,
    *,
    embedder: Optional[FacePresenceDetector] = None,
) -> str:
    """Write resolved status onto a CharacterView; bump row_version on change."""
    status = resolve_view_face_presence(
        getattr(view, "url", None),
        view_type=getattr(view, "view_type", ""),
        embedder=embedder,
    )
    if getattr(view, "face_presence_status", None) != status:
        view.face_presence_status = status
        view.row_version = int(getattr(view, "row_version", 0) or 0) + 1
    return status


__all__ = [
    "FACE_GATED_VIEW_TYPES",
    "FACE_PRESENCE_ACTIVE_STATES",
    "FacePresenceResult",
    "apply_face_presence_status",
    "detect_face_presence",
    "resolve_view_face_presence",
    "storage_url_to_path",
]
