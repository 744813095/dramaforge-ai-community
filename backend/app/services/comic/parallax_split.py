"""漫剧真视差：把分镜图分成「前景（人物）」和「背景」两层，独立运镜产生立体感。

技术路线（零新依赖，只用 insightface + OpenCV GrabCut + PIL）：
1. insightface FaceAnalysis 检测人脸 → 拿到主脸 bbox
2. bbox 喂 OpenCV GrabCut 当 foreground 种子 → 抠出人物前景 mask
3. 后续用 Pillow 合成：
   - 背景层：原图 + zoompan 大幅运镜（1.0→1.50）
   - 前景层：抠出来的人物 + 轻微运镜（1.0→1.10）
   - alpha 合成：背景在下、前景在上 → 出现明显视差
4. 失败降级：无人脸/抠图失败 → 退回单层 zoompan

人脸模型由使用者显式配置，本机未配置时采用单层运镜。
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
from PIL import Image, ImageFilter

from ..local_face_models import LocalFaceAnalysis, configured_model_dir

logger = logging.getLogger(__name__)

# 缓存：单进程内同一张图只跑一次抠图（同一镜重渲染时省时间）
_MASK_CACHE: dict[str, Optional[Path]] = {}
_MASK_LOCK = threading.Lock()


def _detect_largest_face_bbox(image_path: Path) -> Optional[Tuple[int, int, int, int]]:
    """用 insightface 检测图中最大人脸 bbox，返回 (x1, y1, x2, y2)。无脸返回 None。"""
    if configured_model_dir() is None:
        return None
    try:
        app = LocalFaceAnalysis(recognition=False, det_size=320)
        img = _read_bgr(image_path)
        if img is None:
            return None
        faces = app.get(img)
        if not faces:
            return None
        # bbox: [x1, y1, x2, y2, score]
        best = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
        x1, y1, x2, y2 = best.bbox[:4]
        return (int(x1), int(y1), int(x2), int(y2))
    except Exception as exc:
        logger.debug("人脸检测失败: %s", exc)
        return None


def _read_bgr(path: Path) -> Optional[np.ndarray]:
    """读图为 BGR numpy（OpenCV / insightface 期望格式）。"""
    try:
        import cv2
        arr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        return arr
    except Exception:
        try:
            from PIL import Image as _Img
            img = _Img.open(path).convert("RGB")
            arr = np.asarray(img)
            # RGB → BGR
            return arr[:, :, ::-1].copy()
        except Exception:
            return None


def _grabcut_foreground(image_path: Path, face_bbox: Optional[Tuple[int, int, int, int]]) -> Optional[Image.Image]:
    """用 GrabCut 抠出前景人物，返回带 alpha 通道的 PIL Image。失败返回 None。

    face_bbox: 用作 foreground 种子区域；如果没传，全图当 probable background（基本等于不抠）。
    """
    try:
        import cv2
    except Exception:
        return None
    bgr = _read_bgr(image_path)
    if bgr is None:
        return None
    h, w = bgr.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    bgd_model = np.zeros((1, 65), np.float64)
    fgd_model = np.zeros((1, 65), np.float64)

    # 矩形框：默认全图
    rect = (2, 2, w - 3, h - 3)
    iterations = 3

    if face_bbox is not None:
        x1, y1, x2, y2 = face_bbox
        # 把人脸 bbox 稍微外扩 30%，作为 GrabCut 前景框
        bw = x2 - x1
        bh = y2 - y1
        pad_x = int(bw * 0.30)
        pad_y = int(bh * 0.30)
        # 上方更多 padding（人物有头发）
        rx1 = max(1, x1 - pad_x)
        ry1 = max(1, y1 - int(pad_y * 1.8))
        rx2 = min(w - 2, x2 + pad_x)
        ry2 = min(h - 2, y2 + int(pad_y * 0.8))
        rect = (rx1, ry1, rx2 - rx1, ry2 - ry1)
        iterations = 5  # 人脸场景多迭代几次更稳

    try:
        cv2.grabCut(bgr, mask, rect, bgd_model, fgd_model, iterations, cv2.GC_INIT_WITH_RECT)
    except Exception as exc:
        logger.debug("GrabCut 失败: %s", exc)
        return None

    # mask: 0=BG, 1=FG, 2=probable BG, 3=probable FG → 前景=1 or 3
    fg_mask = np.where((mask == 1) | (mask == 3), 255, 0).astype(np.uint8)

    # 形态学清理：闭运算补洞 + 开运算去噪
    try:
        import cv2
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel, iterations=2)
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel, iterations=1)
        # 高斯模糊 alpha 边缘，让前景和背景融合不生硬
        fg_mask = cv2.GaussianBlur(fg_mask, (7, 7), 0)
    except Exception:
        pass

    # BGR → RGB → PIL RGBA
    rgb = bgr[:, :, ::-1]
    pil = Image.fromarray(rgb)
    alpha = Image.fromarray(fg_mask, mode="L")
    pil.putalpha(alpha)
    return pil


def split_foreground_background(
    image_path: Path,
    cache_dir: Optional[Path] = None,
) -> Tuple[Path, Path]:
    """把 image_path 切成前景 PNG + 背景 PNG，返回两个本地路径。

    失败时：背景 = 原图副本，前景 = 全透明 1×1（占位）。调用方按 (bg, fg) 合成即可。
    缓存：cache_dir / {image_path.stem}_fg.png
    """
    image_path = Path(image_path)
    cache_dir = Path(cache_dir or image_path.parent)
    fg_cache = cache_dir / f"{image_path.stem}_fg.png"

    with _MASK_LOCK:
        if fg_cache.exists():
            # 缓存命中 → 背景复制一份
            bg_cache = cache_dir / f"{image_path.stem}_bg.png"
            if not bg_cache.exists():
                Image.open(image_path).convert("RGB").save(bg_cache)
            return bg_cache, fg_cache

    bbox = _detect_largest_face_bbox(image_path)
    fg_img = _grabcut_foreground(image_path, bbox) if bbox is not None else None

    # 背景：原图（无论抠图成功与否）
    bg = Image.open(image_path).convert("RGB")
    bg_path = cache_dir / f"{image_path.stem}_bg.png"
    bg.save(bg_path)

    if fg_img is None:
        # 抠图失败 → fg = 全透明占位
        fg_img = Image.new("RGBA", bg.size, (0, 0, 0, 0))
    fg_img.save(fg_cache)

    with _MASK_LOCK:
        _MASK_CACHE[str(image_path)] = fg_cache

    return bg_path, fg_cache


def is_parallax_split_cached(image_path: Path) -> bool:
    """检查这张图是否已经切过层（前景 PNG 是否存在）。"""
    image_path = Path(image_path)
    return (image_path.parent / f"{image_path.stem}_fg.png").exists()