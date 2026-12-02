"""zoompan 运镜渲染：静态图 + motion + 时长 → mp4 clip。纯本地 ffmpeg，确定性。"""
import asyncio
from pathlib import Path

from ..media.constants import VIDEO_ENCODE_ARGS

FPS = 30
STILL_MOTION_TYPES = {"still", "hold", "none"}

# 运镜幅度常量（v2 提幅版）
# push/pull：1.0 → 1.45（推近 45%，肉眼明显）
# pan/track：固定 1.25 倍 + 大幅位移
# static：1.0 → 1.15（避免死图，但比 v1 的 5% 明显）
# 关键帧 ease：cubic-in-out 让运镜节奏更像真人短视频
PUSH_STRENGTH = 0.45
PULL_STRENGTH = 0.40
PAN_TRACK_ZOOM = 1.25
STATIC_BREATH = 0.15


def _ease(p: str) -> str:
    """cubic-in-out 缓动：0→0.5→1。开头慢、中间快、结尾慢，避免匀速的塑料感。"""
    return f"({p})*({p})*(3-2*({p}))"


def _expressions(mtype: str, n: int) -> tuple:
    """返回 (z, x, y) zoompan 表达式。on=输出帧序号(0..n-1)。

    约定 z>=1 恒成立：zoompan 裁剪的是放大后的窗口，永远覆盖画面，不露黑边。
    v2：运镜幅度 +45%、cubic-in-out 缓动；比 v1 的"放大放小"明显得多。
    """
    denom = max(n - 1, 1)
    p = f"on/{denom}"  # 进度 0→1
    ep = _ease(p)      # 缓动进度
    cx = "iw/2-(iw/zoom/2)"   # 水平居中
    cy = "ih/2-(ih/zoom/2)"   # 垂直居中
    if mtype == "push":
        return f"1.0+{PUSH_STRENGTH}*{ep}", cx, cy
    if mtype == "pull":
        return f"1.0+{PULL_STRENGTH}-{PULL_STRENGTH}*{ep}", cx, cy
    if mtype == "pan":      # 横摇：固定放大 + 大幅位移
        z = f"{PAN_TRACK_ZOOM}"
        x = f"(iw-iw/zoom)*{ep}"
        return z, x, cy
    if mtype == "track":    # 跟移：固定放大 + 斜向位移
        z = f"{PAN_TRACK_ZOOM}"
        x = f"(iw-iw/zoom)*{ep}"
        y = f"(ih-ih/zoom)*{ep}"
        return z, x, y
    if mtype == "pan_up":   # 上摇：人物→天空
        z = f"{PAN_TRACK_ZOOM}"
        x = cx
        y = f"(ih-ih/zoom)*{ep}"
        return z, x, y
    if mtype == "pan_down": # 下摇：天空→人物
        z = f"{PAN_TRACK_ZOOM}"
        x = cx
        y = f"(ih-ih/zoom)*(1-{ep})"
        return z, x, y
    if mtype == "zoom_face": # 锁脸推近：推到 1.55 倍（特写）
        return f"1.0+0.55*{ep}", cx, cy
    # static：呼吸式推近，比 v1 的 5% 明显，但仍低调
    return f"1.0+{STATIC_BREATH}*{ep}", cx, cy


async def render_motion_clip(
    image_path: Path,
    motion: dict,
    duration: float,
    out_path: Path,
    size: tuple = (1080, 1920),
) -> Path:
    """渲染单镜运镜 clip。

    image_path: 静态漫画分镜图
    motion: {"type": push|pull|pan|track|static|still}
    duration: 秒（一般 = 该镜配音时长）
    size: 输出 (w, h)，默认竖屏 9:16
    """
    if duration <= 0:
        raise ValueError("duration 必须为正")
    w, h = size
    n = max(int(round(duration * FPS)), 1)
    mtype = (motion or {}).get("type", "static")

    if mtype in STILL_MOTION_TYPES:
        vf = (
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=white,setsar=1,"
            f"format=yuv420p"
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-loop", "1", "-i", str(image_path),
            "-vf", vf, "-t", f"{duration:.3f}", "-r", str(FPS),
            *VIDEO_ENCODE_ARGS, str(out_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"静止帧渲染失败: {stderr.decode(errors='ignore')[-800:]}")
        return out_path

    z, x, y = _expressions(mtype, n)

    # 先把图按输出宽高比 cover 裁剪到 WxH，再 zoompan（s=输出尺寸）。
    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=increase,"
        f"crop={w}:{h},setsar=1,"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={n}:s={w}x{h}:fps={FPS},"
        f"format=yuv420p"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-i", str(image_path),
        "-vf", vf, "-t", f"{duration:.3f}", "-r", str(FPS),
        *VIDEO_ENCODE_ARGS, str(out_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"运镜渲染失败: {stderr.decode(errors='ignore')[-800:]}")
    return out_path
