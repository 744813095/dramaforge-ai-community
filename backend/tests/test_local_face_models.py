import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from app.services import local_face_models as models
from app.services.comic import face_compare, parallax_split
from app.services.face_consistency import bridge


def test_implicit_cached_models_never_enable_detection(monkeypatch, tmp_path):
    default_pack = tmp_path / ".insightface" / "models" / "buffalo_l"
    default_pack.mkdir(parents=True)
    (default_pack / "detection.onnx").touch()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DF_FACE_MODEL_DIR", raising=False)
    assert face_compare.get_default_embedder() is None
    assert bridge.get_working_embedder() is None
    assert not bridge.face_venv_available()
    assert parallax_split._detect_largest_face_bbox(tmp_path / "frame.png") is None
    with pytest.raises(ValueError, match="DF_FACE_MODEL_DIR"):
        models.LocalFaceAnalysis(recognition=True)

    script = Path(__file__).resolve().parents[1] / "scripts" / "face_embed_once.py"
    result = subprocess.run([sys.executable, str(script), str(__file__)], capture_output=True, text=True)
    assert json.loads(result.stdout)["error"] == "licensed_model_not_configured"


def test_explicit_local_files_are_loaded_offline(monkeypatch, tmp_path):
    monkeypatch.setenv("DF_FACE_MODEL_DIR", str(tmp_path))
    (tmp_path / "recognition.onnx").write_bytes(b"stub recognizer")
    assert models.configured_model_dir() is None
    (tmp_path / "detection.onnx").write_bytes(b"stub detector")
    detector = Mock(taskname="detection")
    detector.detect.return_value = (np.array([[0, 1, 2, 3, 0.9]]), [np.ones((5, 2))])
    recognizer = Mock(taskname="recognition")
    loader = Mock(side_effect=[detector, recognizer, detector])
    monkeypatch.setitem(sys.modules, "insightface.model_zoo", types.SimpleNamespace(get_model=loader))
    monkeypatch.setitem(sys.modules, "insightface.app.common", types.SimpleNamespace(Face=types.SimpleNamespace))

    image = np.zeros((10, 10, 3), dtype=np.uint8)
    face, = models.LocalFaceAnalysis(recognition=True).get(image)
    assert face.det_score == pytest.approx(0.9)
    recognizer.get.assert_called_once_with(image, face)
    models.LocalFaceAnalysis(recognition=False, det_size=320)
    expected = ["detection.onnx", "recognition.onnx", "detection.onnx"]
    for call, name in zip(loader.call_args_list, expected, strict=True):
        assert call.args == (str(tmp_path / name),)
        assert call.kwargs == {"download": False, "providers": ["CPUExecutionProvider"]}


def test_changing_weights_separates_persisted_anchors(monkeypatch, tmp_path):
    monkeypatch.setenv("DF_FACE_MODEL_DIR", str(tmp_path))
    (tmp_path / "detection.onnx").write_bytes(b"detector")
    recog = tmp_path / "recognition.onnx"
    recog.write_bytes(b"model 1")
    first = models.active_model_id.__wrapped__()
    recog.write_bytes(b"model 2")
    assert first != models.active_model_id.__wrapped__()
