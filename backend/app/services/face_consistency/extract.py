"""Extract dual-anchor face embeddings for a confirmed sheet revision."""
from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple

import numpy as np

from ..local_face_models import active_model_id
from .bridge import get_working_embedder
from .presence import storage_url_to_path

ACTIVE_MODEL = active_model_id()


def vector_to_blob(vec: np.ndarray) -> Tuple[bytes, int]:
    arr = np.asarray(vec, dtype="<f4").ravel()
    return arr.tobytes(order="C"), int(arr.size)


def extract_face_embedding(
    path: str | Path,
    *,
    embedder=None,
) -> Tuple[str, Optional[bytes], int]:
    """Return ``(status, embedding_bytes, dim)``.

    status: ready | extract_failed | unavailable
    """
    file_path = Path(path)
    if not file_path.is_file():
        return "unavailable", None, 0
    detector = embedder if embedder is not None else get_working_embedder()
    if detector is None:
        return "unavailable", None, 0
    try:
        vec = detector.embed(str(file_path))
    except Exception:
        return "unavailable", None, 0
    if vec is None:
        return "extract_failed", None, 0
    blob, dim = vector_to_blob(vec)
    return "ready", blob, dim


def extract_from_view_url(
    url: Optional[str],
    *,
    embedder=None,
) -> Tuple[str, Optional[bytes], int]:
    path = storage_url_to_path(url)
    if path is None:
        return "unavailable", None, 0
    return extract_face_embedding(path, embedder=embedder)


def aggregate_anchor_status(statuses: list[str]) -> str:
    ready = sum(1 for s in statuses if s == "ready")
    terminal_fail = sum(
        1 for s in statuses if s in ("extract_failed", "unavailable", "invalid")
    )
    if ready >= 2:
        return "ready"
    if ready == 1 and terminal_fail >= 1:
        return "partial_ready"
    if ready == 0 and terminal_fail >= 2:
        return "unavailable"
    if ready + terminal_fail == 0:
        return "pending"
    return "pending"


__all__ = [
    "ACTIVE_MODEL",
    "aggregate_anchor_status",
    "extract_face_embedding",
    "extract_from_view_url",
    "vector_to_blob",
]
