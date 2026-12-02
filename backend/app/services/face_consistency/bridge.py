"""Resolve a working face embedder: in-process InsightFace, else .venv-face CLI."""
from __future__ import annotations

import base64
import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Optional

import numpy as np

from ..local_face_models import configured_model_dir
from ..comic.face_compare import FaceEmbedder, get_default_embedder

logger = logging.getLogger(__name__)

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
_FACE_VENV_PYTHON = _BACKEND_ROOT / ".venv-face" / "bin" / "python"
_FACE_CLI = _BACKEND_ROOT / "scripts" / "face_embed_once.py"

_BRIDGE_EMBEDDER: Optional[FaceEmbedder] = None
_BRIDGE_TRIED = False


class FaceEmbedUnavailable(RuntimeError):
    """Detector/model missing — distinct from ``no_face`` (embed returns None)."""


class SubprocessFaceEmbedder:
    """Call ``scripts/face_embed_once.py`` via ``backend/.venv-face``."""

    def __init__(self, python_bin: Path, script: Path, *, timeout_sec: float = 60.0):
        self._python = python_bin
        self._script = script
        self._timeout = timeout_sec

    def _run(self, path: str, *extra: str) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                [str(self._python), str(self._script), str(path), *extra],
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except Exception as exc:
            raise FaceEmbedUnavailable(f"face venv subprocess failed: {exc}") from exc
        line = (proc.stdout or "").strip().splitlines()
        if not line:
            raise FaceEmbedUnavailable(
                f"face venv empty stdout stderr={(proc.stderr or '')[:300]}"
            )
        try:
            return json.loads(line[-1])
        except json.JSONDecodeError as exc:
            raise FaceEmbedUnavailable(f"face venv bad JSON: {line[-1][:200]}") from exc

    def embed(self, path: str) -> Optional[np.ndarray]:
        payload = self._run(path)
        status = payload.get("status")
        if status == "no_face":
            return None
        if status != "ready":
            raise FaceEmbedUnavailable(
                f"face venv status={status} error={payload.get('error')}"
            )
        raw = base64.b64decode(payload["embedding_b64"])
        dim = int(payload.get("dim") or 0)
        if dim <= 0 or len(raw) != dim * 4:
            raise FaceEmbedUnavailable("face venv embedding size mismatch")
        return np.frombuffer(raw, dtype="<f4").copy()

    def analyze(self, path: str) -> dict[str, Any]:
        """Return face_count + all face embeddings (largest first)."""
        payload = self._run(path, "--analyze")
        status = payload.get("status")
        if status == "no_face":
            return {"status": "no_face", "face_count": 0, "faces": []}
        if status != "ready":
            raise FaceEmbedUnavailable(
                f"face venv status={status} error={payload.get('error')}"
            )
        faces_out: list[dict[str, Any]] = []
        for item in payload.get("faces") or []:
            raw = base64.b64decode(item["embedding_b64"])
            dim = int(payload.get("dim") or 0)
            if dim <= 0 or len(raw) != dim * 4:
                continue
            faces_out.append(
                {
                    "embedding": np.frombuffer(raw, dtype="<f4").copy(),
                    "bbox": item.get("bbox"),
                }
            )
        return {
            "status": "ready",
            "face_count": int(payload.get("face_count") or len(faces_out)),
            "faces": faces_out,
        }


def insightface_model_ready() -> bool:
    return configured_model_dir() is not None


def face_venv_available() -> bool:
    return (
        _FACE_VENV_PYTHON.is_file()
        and _FACE_CLI.is_file()
        and insightface_model_ready()
    )


def get_working_embedder() -> Optional[FaceEmbedder]:
    """Prefer in-process InsightFace; fall back to ``.venv-face`` subprocess."""
    global _BRIDGE_EMBEDDER, _BRIDGE_TRIED
    if not insightface_model_ready():
        return None
    if _BRIDGE_TRIED and _BRIDGE_EMBEDDER is not None:
        return _BRIDGE_EMBEDDER
    _BRIDGE_TRIED = True
    local = get_default_embedder()
    if local is not None:
        _BRIDGE_EMBEDDER = local
        return _BRIDGE_EMBEDDER
    if face_venv_available():
        logger.info("using .venv-face subprocess face embedder")
        _BRIDGE_EMBEDDER = SubprocessFaceEmbedder(_FACE_VENV_PYTHON, _FACE_CLI)
        return _BRIDGE_EMBEDDER
    _BRIDGE_EMBEDDER = None
    return None


def reset_working_embedder_cache() -> None:
    """Test helper: clear process-level bridge cache."""
    global _BRIDGE_EMBEDDER, _BRIDGE_TRIED
    _BRIDGE_EMBEDDER = None
    _BRIDGE_TRIED = False


__all__ = [
    "FaceEmbedUnavailable",
    "SubprocessFaceEmbedder",
    "face_venv_available",
    "get_working_embedder",
    "insightface_model_ready",
    "reset_working_embedder_cache",
]
