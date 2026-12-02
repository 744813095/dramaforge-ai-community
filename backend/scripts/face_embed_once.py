#!/usr/bin/env python3
"""One-shot face embed CLI for backend/.venv-face.

Usage:
  .venv-face/bin/python scripts/face_embed_once.py /path/to/image.png
  .venv-face/bin/python scripts/face_embed_once.py /path/to/image.png --analyze

Stdout JSON (default / largest face):
  {"status":"ready","dim":512,"embedding_b64":"...","face_count":N}
  {"status":"no_face"}
  {"status":"unavailable","error":"..."}

Stdout JSON (--analyze, all faces largest-first):
  {"status":"ready","face_count":N,"dim":512,"faces":[{"embedding_b64":"...","bbox":[x1,y1,x2,y2]},...]}
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.local_face_models import LocalFaceAnalysis, configured_model_dir


def _read_image(path: Path):
    img = None
    try:
        import cv2

        img = cv2.imread(str(path))
    except Exception:
        img = None
    if img is not None:
        return img
    try:
        from PIL import Image
        import numpy as np

        with Image.open(path) as im:
            rgb = np.asarray(im.convert("RGB"))
        return rgb[:, :, ::-1].copy()
    except Exception:
        return None


def _face_area(face) -> float:
    x1, y1, x2, y2 = face.bbox
    return float((x2 - x1) * (y2 - y1))


def _face_embedding(face):
    import numpy as np

    emb = getattr(face, "normed_embedding", None)
    if emb is None:
        emb = face.embedding
    return np.asarray(emb, dtype="<f4").ravel()


def main() -> int:
    args = [a for a in sys.argv[1:] if a]
    analyze = "--analyze" in args
    paths = [a for a in args if a != "--analyze"]
    if len(paths) != 1:
        print(json.dumps({"status": "unavailable", "error": "usage: face_embed_once.py <image> [--analyze]"}))
        return 2
    path = Path(paths[0])
    if not path.is_file():
        print(json.dumps({"status": "unavailable", "error": "file_missing"}))
        return 1
    if configured_model_dir() is None:
        print(json.dumps({"status": "unavailable", "error": "licensed_model_not_configured"}))
        return 1

    try:
        app = LocalFaceAnalysis(recognition=True)
        img = _read_image(path)
        if img is None:
            print(json.dumps({"status": "unavailable", "error": "image_unreadable"}))
            return 1
        faces = sorted(app.get(img) or [], key=_face_area, reverse=True)
        if not faces:
            print(json.dumps({"status": "no_face", "face_count": 0}))
            return 0

        if analyze:
            face_payloads = []
            dim = 0
            for face in faces:
                arr = _face_embedding(face)
                dim = int(arr.size)
                x1, y1, x2, y2 = [float(v) for v in face.bbox]
                face_payloads.append(
                    {
                        "embedding_b64": base64.b64encode(arr.tobytes(order="C")).decode("ascii"),
                        "bbox": [x1, y1, x2, y2],
                    }
                )
            print(
                json.dumps(
                    {
                        "status": "ready",
                        "face_count": len(face_payloads),
                        "dim": dim,
                        "faces": face_payloads,
                    }
                )
            )
            return 0

        arr = _face_embedding(faces[0])
        payload = {
            "status": "ready",
            "dim": int(arr.size),
            "face_count": len(faces),
            "embedding_b64": base64.b64encode(arr.tobytes(order="C")).decode("ascii"),
        }
        print(json.dumps(payload))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "unavailable", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
