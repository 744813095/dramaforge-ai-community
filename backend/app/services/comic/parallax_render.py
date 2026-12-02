"""漫剧真视差渲染：背景层 + 前景层独立运镜 → ffmpeg overlay 合成。

输入：原图 path
输出：mp4 视差 clip（无音轨，供后续 mux）

策略：
- 背景层（原图）：zoompan 1.0→1.50 大幅推近（Ken Burns 强运镜）
- 前景层（抠出的人物）：zoompan 1.0→1.05 轻微呼吸（产生立体感）
- alpha 合成：背景在下、前景在上，merge via ffmpeg overlay

ffmpeg vf 大致：
  [1:v]scale=W:H:force_original_aspect_ratio=increase,crop=W:H,
       zoompan=z='...bg...':x='...':y='...':d=N:s=WxH:fps=30 [bg];
  [2:v]scale=W:H,
       zoompan=z='...fg...':x='...':y='...':d=N:s=WxH:fps=30 [fg];
  [bg][fg]overlay=0:0:format=auto

前景如果全透明 → 跳过 overlay，直接当单层背景。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

# 复用 motion_render 的缓动和表达式
from .motion_render import _expressions, FPS
from ..media.constants import VIDEO_ENCODE_ARGS


async def render_parallax_clip(
    bg_path: Path,
    fg_path: Path,
    motion: dict,
    duration: float,
    out_path: Path,
    size: tuple = (1080, 1920),
    *,
    bg_zoom_range: float = 0.50,    # 背景推近幅度（强）
    fg_zoom_range: float = 0.05,    # 前景几乎不动
) -> Path:
    """两层视差渲染。

    bg_path: 背景层图（必须是 RGB 或 RGBA 全填充）
    fg_path: 前景层图（RGBA，alpha=0 表示透明；全透明则跳过 overlay）
    motion:  决定方向（push/pull/pan/track/static/zoom_face）
    """
    if duration <= 0:
        raise ValueError("duration 必须为正")
    w, h = size
    n = max(int(round(duration * FPS)), 1)
    mtype = (motion or {}).get("type", "push")

    # 检查前景是否有效（非全透明）
    has_fg = await _check_fg_has_content(fg_path)

    # 背景层表达式
    z_bg_expr, x_bg_expr, y_bg_expr = _build_layer_exprs(mtype, n, bg_zoom_range, layer="bg")
    # 前景层表达式（轻微 push，居中不移动）
    z_fg_expr, x_fg_expr, y_fg_expr = _build_layer_exprs(mtype, n, fg_zoom_range, layer="fg")

    if has_fg:
        # 两层独立 zoompan → overlay
        vf = (
            # 背景：cover 缩放到 WxH，再 zoompan
            f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,"
            f"zoompan=z='{z_bg_expr}':x='{x_bg_expr}':y='{y_bg_expr}':"
            f"d={n}:s={w}x{h}:fps={FPS}[bg];"
            # 前景：scale 保留 alpha，再 zoompan（同样的 WxH）
            f"[1:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,"
            f"zoompan=z='{z_fg_expr}':x='{x_fg_expr}':y='{y_fg_expr}':"
            f"d={n}:s={w}x{h}:fps={FPS},format=yuva420p[fg];"
            f"[bg][fg]overlay=0:0:format=auto,"
            f"format=yuv420p"
        )
        input_args = ["-i", str(bg_path), "-i", str(fg_path)]
    else:
        # 没有前景 → 单层
        vf = (
            f"scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},setsar=1,"
            f"zoompan=z='{z_bg_expr}':x='{x_bg_expr}':y='{y_bg_expr}':"
            f"d={n}:s={w}x{h}:fps={FPS},"
            f"format=yuv420p"
        )
        input_args = ["-i", str(bg_path)]

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    args = ["-y", *input_args, "-vf", vf, "-t", f"{duration:.3f}", "-r", str(FPS),
            *VIDEO_ENCODE_ARGS, str(out_path)]
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"视差渲染失败: {stderr.decode(errors='ignore')[-800:]}")
    return out_path


def _build_layer_exprs(mtype: str, n: int, zoom_range: float, *, layer: str) -> tuple:
    """为指定层构建 zoompan 表达式。

    layer='bg'：根据 motion 大幅运镜
    layer='fg'：几乎不动，仅轻微缩放呼吸
    """
    denom = max(n - 1, 1)
    p = f"on/{denom}"
    cx = "iw/2-(iw/zoom/2)"
    cy = "ih/2-(ih/zoom/2)"

    if layer == "fg":
        # 前景几乎不动：1.0 → 1.0+zoom_range，恒居中
        return f"1.0+{zoom_range}*({p})*({p})*(3-2*({p}))", cx, cy

    # 背景：按 motion 大幅推近/横摇/斜移
    base_z = 1.0 + zoom_range
    ep = f"({p})*({p})*(3-2*({p}))"
    if mtype == "push":
        return f"1.0+{zoom_range}*{ep}", cx, cy
    if mtype == "pull":
        return f"1.0+{zoom_range}-{zoom_range}*{ep}", cx, cy
    if mtype == "zoom_face":
        return f"1.0+{zoom_range + 0.10}*{ep}", cx, cy  # 特写镜头推得更猛
    if mtype == "pan":
        return f"{base_z:.3f}", f"(iw-iw/zoom)*{ep}", cy
    if mtype == "track":
        return f"{base_z:.3f}", f"(iw-iw/zoom)*{ep}", f"(ih-ih/zoom)*{ep}"
    if mtype == "pan_up":
        return f"{base_z:.3f}", cx, f"(ih-ih/zoom)*{ep}"
    if mtype == "pan_down":
        return f"{base_z:.3f}", cx, f"(ih-ih/zoom)*(1-{ep})"
    # static：背景也推一点
    return f"1.0+{zoom_range * 0.5}*{ep}", cx, cy


async def _check_fg_has_content(fg_path: Path) -> bool:
    """快速检查前景 PNG 是否非全透明（如果全透明就跳过 overlay）。"""
    try:
        from PIL import Image
        img = Image.open(fg_path)
        if img.mode != "RGBA":
            return False
        alpha = img.split()[-1]
        # 采样几个点
        w, h = alpha.size
        if w < 4 or h < 4:
            return False
        # 检查 5×5 网格是否有 alpha > 0
        samples = []
        for i in range(5):
            for j in range(5):
                x = min(w - 1, i * (w // 5) + w // 10)
                y = min(h - 1, j * (h // 5) + h // 10)
                samples.append(alpha.getpixel((x, y)))
        return any(s > 8 for s in samples)
    except Exception:
        return False