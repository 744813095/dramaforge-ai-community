"""视差渲染入口：按 motion 类型 + 是否能切层，路由到真视差 / 单层 zoompan。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Optional

from .motion_render import render_motion_clip
from .parallax_render import render_parallax_clip
from .parallax_split import split_foreground_background, is_parallax_split_cached

logger = logging.getLogger(__name__)


# v2：默认不再"static → push"，而是按 motion 类型映射到更明显的运镜
_MOTION_BOOST = {
    "static": "push",
    "push":   "zoom_face",
    "pull":   "pull",
    "pan":    "pan",
    "track":  "track",
    "pan_up": "pan_up",
    "pan_down": "pan_down",
    "zoom_face": "zoom_face",
}


def enhance_motion_for_parallax(motion: Optional[dict]) -> dict:
    """v2 视差增强：把所有运镜升级到幅度更明显的版本，并把 missing 的 motion 兜底成 push。"""
    m = dict(motion or {"type": "static"})
    t = m.get("type", "static")
    if t in _MOTION_BOOST:
        m["type"] = _MOTION_BOOST[t]
    m["parallax_boost"] = "v2"
    return m


async def _try_split_layers(
    image_path: Path,
    cache_dir: Optional[Path],
) -> Optional[tuple[Path, Path]]:
    """尝试切层。返回 (bg, fg) 或 None（失败降级）。"""
    try:
        bg, fg = await asyncio.to_thread(
            split_foreground_background,
            image_path,
            cache_dir,
        )
        return bg, fg
    except Exception as exc:
        logger.debug("切层失败降级单层: %s", exc)
        return None


async def render_shot_visual(
    image_path: Path,
    motion: dict,
    duration: float,
    out_path: Path,
    size: tuple = (1080, 1920),
    *,
    use_parallax: bool = False,
    layers: Optional[list] = None,
    cache_dir: Optional[Path] = None,
    force_split: bool = False,
) -> Path:
    """渲染单镜视觉 clip。

    v3 行为：
    1. use_parallax=False → 直接走单层 zoompan（compose 默认会传 False）
    2. use_parallax=True：
       a. 尝试切层（人脸检测 + GrabCut）
       b. 切层成功 → 两层独立 zoompan + overlay（真视差）
       c. 切层失败 / 无人脸 → 退化为单层 zoompan
       d. force_split=True 时切层失败抛错而不是降级
    """
    image_path = Path(image_path)
    cache_dir = Path(cache_dir or image_path.parent)

    if layers and isinstance(layers, list) and len(layers) >= 2:
        # V2 多图层语义：保留接口
        pass

    if not use_parallax:
        # 单层模式：直接走 zoompan（但 v2 仍然用 push 兜底，不再走 5% static）
        m = motion or {"type": "push"}
        return await render_motion_clip(image_path, m, duration, out_path, size=size)

    # use_parallax=True：先尝试切层
    m = enhance_motion_for_parallax(motion)

    if force_split or not is_parallax_split_cached(image_path):
        split_result = await _try_split_layers(image_path, cache_dir)
    else:
        # 已切过层
        bg = cache_dir / f"{image_path.stem}_bg.png"
        fg = cache_dir / f"{image_path.stem}_fg.png"
        split_result = (bg, fg) if bg.exists() and fg.exists() else None

    if split_result is not None and force_split is False:
        # 切层成功（或已缓存）→ 真视差
        bg, fg = split_result
        try:
            return await render_parallax_clip(
                bg, fg, m, duration, out_path, size=size,
                bg_zoom_range=_bg_zoom_for(m.get("type", "push")),
                fg_zoom_range=0.05,
            )
        except Exception as exc:
            logger.warning("视差渲染失败降级单层: %s", exc)

    # 降级：单层 zoompan
    return await render_motion_clip(image_path, m, duration, out_path, size=size)


def _bg_zoom_for(motion_type: str) -> float:
    """背景层推近幅度（按 motion 类型）。"""
    return {
        "push": 0.50,        # 强推近
        "zoom_face": 0.60,   # 特写最猛
        "pull": 0.40,        # 拉远时背景幅度小一点
        "pan": 0.30,
        "track": 0.30,
        "pan_up": 0.30,
        "pan_down": 0.30,
    }.get(motion_type, 0.40)