"""漫剧角色一致性：InsightFace 人脸对比。

设计要点：
- InsightFace / onnxruntime 为可选重依赖，未安装时全部优雅降级（相似度返回 None），
  与项目其余 CV/视频能力一致（lazy import + try/except）。
- 纯逻辑（余弦相似度、打分、分级、汇总）与模型推理解耦，便于注入 fake embedder 测试。
"""

from __future__ import annotations

import threading
from typing import Any, Optional, Protocol

import numpy as np

from ..local_face_models import LocalFaceAnalysis, configured_model_dir

# 同一人 arcface 余弦相似度经验阈值（归一化嵌入）
_GRADE_A = 0.50   # 强一致
_GRADE_B = 0.35   # 可接受
_GRADE_C = 0.20   # 偏弱
# 低于 _GRADE_C 视为明显不一致

# 出图质检触发重出的相似度下限：低于此值认为脸跑了
FACE_RETRY_THRESHOLD = _GRADE_B


class FaceEmbedder(Protocol):
    """人脸特征提取器：输入图片路径，返回主脸归一化嵌入；无脸返回 None。"""

    def embed(self, path: str) -> Optional[np.ndarray]: ...


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """两个向量的余弦相似度，裁剪到 [-1, 1]，模长为 0 返回 0。"""
    a = np.asarray(a, dtype=np.float64).ravel()
    b = np.asarray(b, dtype=np.float64).ravel()
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.clip(np.dot(a, b) / (na * nb), -1.0, 1.0))


def compare_images(
    ref_path: str,
    target_path: str,
    *,
    embedder: Optional[FaceEmbedder] = None,
) -> Optional[float]:
    """对比两张图主脸的相似度；任一张未检测到人脸（或无可用 embedder）返回 None。"""
    embedder = embedder or get_default_embedder()
    if embedder is None:
        return None
    ref_vec = embedder.embed(str(ref_path))
    if ref_vec is None:
        return None
    tgt_vec = embedder.embed(str(target_path))
    if tgt_vec is None:
        return None
    return cosine_similarity(ref_vec, tgt_vec)


def face_similarity_to_score(similarity: Optional[float]) -> tuple[int, Optional[str]]:
    """把脸相似度映射成质检分数增量与问题描述。

    None（无脸/无 embedder）→ 中性 (0, None)，不影响既有启发式分数。
    """
    if similarity is None:
        return 0, None
    if similarity >= _GRADE_A:
        return 10, None
    if similarity >= _GRADE_B:
        return 0, None
    if similarity >= _GRADE_C:
        # English machine flags for retry_protocol; Chinese kept in details elsewhere.
        return -15, "low_face_similarity"
    return -35, "face_drift"


def consistency_grade(similarity: Optional[float]) -> str:
    if similarity is None:
        return "N/A"
    if similarity >= _GRADE_A:
        return "A"
    if similarity >= _GRADE_B:
        return "B"
    if similarity >= _GRADE_C:
        return "C"
    return "D"


def summarize_face_consistency(per_shot: list[dict]) -> dict[str, Any]:
    """聚合各分镜的脸相似度：均值/最小值/分级/低分镜清单。"""
    sims = [
        float(item["similarity"])
        for item in per_shot
        if item.get("similarity") is not None
    ]
    compared = len(sims)
    skipped = len(per_shot) - compared
    if not sims:
        return {
            "compared": 0,
            "skipped": skipped,
            "avg_similarity": None,
            "min_similarity": None,
            "grade": "N/A",
            "flagged_shots": [],
        }
    avg = sum(sims) / compared
    flagged = [
        int(item["shot_number"])
        for item in per_shot
        if item.get("similarity") is not None
        and float(item["similarity"]) < FACE_RETRY_THRESHOLD
    ]
    return {
        "compared": compared,
        "skipped": skipped,
        "avg_similarity": avg,
        "min_similarity": min(sims),
        "grade": consistency_grade(avg),
        "flagged_shots": flagged,
    }


async def evaluate_episode_face_consistency(
    db: Any,
    episode_id: int,
    *,
    embedder: Optional[FaceEmbedder] = None,
) -> dict[str, Any]:
    """逐镜对比分镜图主脸与主角立绘，给出每镜相似度与整集汇总。

    无 InsightFace（embedder 为 None）或主角无立绘时 available=False，优雅降级。
    """
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from ...models.character import Character
    from ...models.project import Episode
    from ...models.storyboard import Storyboard
    from .face_lock import protagonist_for_shot
    from .images import resolve_local_image_path

    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")

    char_stmt = (
        select(Character)
        .where(Character.project_id == ep.project_id)
        .order_by(Character.sort_order)
    )
    characters = list((await db.execute(char_stmt)).scalars().all())
    protagonist = protagonist_for_shot(characters, [])

    embedder = embedder if embedder is not None else get_default_embedder()
    base: dict[str, Any] = {
        "episode_id": episode_id,
        "protagonist": protagonist.name if protagonist else None,
        "portrait_url": protagonist.image_url if protagonist else None,
        "shots": [],
        "summary": summarize_face_consistency([]),
    }
    if embedder is None:
        return {**base, "available": False, "reason": "未配置可用的授权人脸模型，或缺少可选推理依赖"}
    if not protagonist or not protagonist.image_url:
        return {**base, "available": False, "reason": "主角缺少立绘参考，无法对比"}

    try:
        portrait_path = await resolve_local_image_path(protagonist.image_url)
    except Exception as exc:
        return {**base, "available": False, "reason": f"主角立绘不可用：{str(exc)[:60]}"}

    sb_stmt = (
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
        .options(selectinload(Storyboard.characters))
    )
    storyboards = list((await db.execute(sb_stmt)).scalars().all())

    shots: list[dict[str, Any]] = []
    for sb in storyboards:
        if not sb.first_frame_image:
            continue
        # 该镜未出现主角则跳过对比
        names = [c.name for c in sb.characters]
        if names and protagonist.name not in names:
            continue
        try:
            shot_path = await resolve_local_image_path(sb.first_frame_image)
            sim = compare_images(str(portrait_path), str(shot_path), embedder=embedder)
        except Exception:
            sim = None
        shots.append({
            "shot_number": sb.shot_number,
            "similarity": sim,
            "grade": consistency_grade(sim),
        })

    return {
        **base,
        "available": True,
        "shots": shots,
        "summary": summarize_face_consistency(shots),
    }


# --------------------------------------------------------------------------- #
# InsightFace 后端（可选，重依赖；未安装时返回 None embedder）
# --------------------------------------------------------------------------- #

_DEFAULT_EMBEDDER: Optional[FaceEmbedder] = None
_EMBEDDER_LOCK = threading.Lock()
_EMBEDDER_TRIED = False


def insightface_available() -> bool:
    if configured_model_dir() is None:
        return False
    try:
        import insightface  # noqa: F401
    except Exception:
        return False
    return True


class InsightFaceEmbedder:
    """基于 insightface FaceAnalysis 的主脸嵌入提取（取检测框最大的脸）。"""

    def __init__(self, det_size: int = 640):
        self._app = LocalFaceAnalysis(recognition=True, det_size=det_size)

    def embed(self, path: str) -> Optional[np.ndarray]:
        analyzed = self.analyze(path)
        if analyzed.get("status") != "ready" or not analyzed.get("faces"):
            return None
        return np.asarray(analyzed["faces"][0]["embedding"], dtype=np.float32)

    def analyze(self, path: str) -> dict[str, Any]:
        """Return all faces largest-first for first-frame QC."""
        img = self._read_image(path)
        if img is None:
            return {"status": "unavailable", "face_count": 0, "faces": []}
        faces = self._app.get(img) or []
        if not faces:
            return {"status": "no_face", "face_count": 0, "faces": []}

        def _area(f: Any) -> float:
            x1, y1, x2, y2 = f.bbox
            return float((x2 - x1) * (y2 - y1))

        ordered = sorted(faces, key=_area, reverse=True)
        out: list[dict[str, Any]] = []
        for face in ordered:
            emb = getattr(face, "normed_embedding", None)
            if emb is None:
                emb = face.embedding
            x1, y1, x2, y2 = [float(v) for v in face.bbox]
            out.append(
                {
                    "embedding": np.asarray(emb, dtype=np.float32).ravel(),
                    "bbox": [x1, y1, x2, y2],
                }
            )
        return {"status": "ready", "face_count": len(out), "faces": out}

    @staticmethod
    def _read_image(path: str) -> Optional[np.ndarray]:
        try:
            import cv2

            img = cv2.imread(str(path))
            if img is not None:
                return img
        except Exception:
            pass
        # cv2 不可用时退回 Pillow（转 BGR 以匹配 insightface 预期）
        try:
            from PIL import Image

            with Image.open(str(path)) as im:
                rgb = np.asarray(im.convert("RGB"))
            return rgb[:, :, ::-1].copy()
        except Exception:
            return None


def get_default_embedder() -> Optional[FaceEmbedder]:
    """进程内单例；insightface/onnx 不可用或模型加载失败时返回 None（优雅降级）。"""
    global _DEFAULT_EMBEDDER, _EMBEDDER_TRIED
    if configured_model_dir() is None:
        return None
    if _EMBEDDER_TRIED:
        return _DEFAULT_EMBEDDER
    with _EMBEDDER_LOCK:
        if _EMBEDDER_TRIED:
            return _DEFAULT_EMBEDDER
        _EMBEDDER_TRIED = True
        try:
            _DEFAULT_EMBEDDER = InsightFaceEmbedder()
        except Exception:
            _DEFAULT_EMBEDDER = None
    return _DEFAULT_EMBEDDER
