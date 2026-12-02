"""Load only explicitly selected local InsightFace-compatible ONNX weights."""
from __future__ import annotations

import hashlib
import os
from functools import lru_cache
from pathlib import Path


def configured_model_dir() -> Path | None:
    setting = os.environ.get("DF_FACE_MODEL_DIR")
    if not setting:
        return None
    directory = Path(setting)
    if directory.is_absolute() and all(
        (directory / name).is_file() for name in ("detection.onnx", "recognition.onnx")
    ):
        return directory
    return None


@lru_cache(maxsize=1)
def active_model_id() -> str:
    """Keep stored anchors separate when the operator changes weights and restarts."""
    directory = configured_model_dir()
    if directory is None:
        return "insightface:disabled"
    fingerprint = hashlib.sha256()
    try:
        for name in ("detection.onnx", "recognition.onnx"):
            digest = hashlib.sha256()
            with (directory / name).open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            fingerprint.update(digest.digest())
    except OSError:
        return "insightface:disabled"
    return f"insightface:{fingerprint.hexdigest()}"


class LocalFaceAnalysis:
    """Runs the detector and optional recognizer without resolving a model pack."""

    def __init__(self, *, recognition: bool, det_size: int = 640):
        directory = configured_model_dir()
        if directory is None:
            raise ValueError("请通过 DF_FACE_MODEL_DIR 配置已获授权的本地人脸模型。")
        from insightface.model_zoo import get_model

        def load(task: str):
            model = get_model(str(directory / f"{task}.onnx"), download=False,
                              providers=["CPUExecutionProvider"])
            if model is None or model.taskname != task:
                raise ValueError(f"模型与 {task} 任务不兼容")
            return model

        self.detector = load("detection")
        self.detector.prepare(-1, input_size=(det_size, det_size), det_thresh=0.5)
        self.recognizer = load("recognition") if recognition else None
        if self.recognizer is not None:
            self.recognizer.prepare(-1)

    def get(self, image):
        from insightface.app.common import Face

        boxes, landmarks = self.detector.detect(image)
        faces = []
        for index, box in enumerate(boxes):
            points = landmarks[index] if landmarks is not None else None
            face = Face(bbox=box[:4], kps=points, det_score=box[4])
            if self.recognizer is not None:
                if points is None:
                    raise ValueError("人脸识别需要支持五点关键点的检测模型")
                self.recognizer.get(image, face)
            faces.append(face)
        return faces
