"""字幕叠加 —— 绕开本机 ffmpeg 缺失 libass 的问题。

背景（实测）
------------
本机 ffmpeg 8.1（homebrew）**未编译 libass**：`subtitles` / `ass` / `drawtext`
全部缺失。`comic/compose.py:252` 有守卫（`ffmpeg_has_filter("subtitles")`），
所以不会报错，但**字幕被静默丢弃**。竖屏引流视频大量用户静音观看，
没字幕 = 没钩子。

方案
----
用项目**已有**的 Chrome headless 渲染管线（见 `ai_video/html_slide.py`
的 `find_chrome_executable()`）把每条字幕渲成**透明 PNG 字幕条**
（`--default-background-color=00000000` → RGBA 输出，已实测），
再用 ffmpeg `overlay` + `enable=between(t,s,e)` 分时叠加。

为什么不用 Pillow：项目未装 Pillow（要改依赖），而且 HTML/CSS 的
`-webkit-text-stroke` + `paint-order` 描边、圆角半透明底、自动换行
比 PIL 手画好看得多，且零新依赖。

叠加顺序：`compose → film_grade → burn_captions`。
字幕必须在 film_grade **之后**，否则胶片颗粒会盖在字幕上，字幕变毛边。
"""

from __future__ import annotations

import asyncio
import html as html_mod
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..ai_video.html_slide import find_chrome_executable
from ..media.ffmpeg import has_audio_stream, run_ffmpeg
from .film_grade import DELIVERY_SIZE, delivery_scale_pad_filter

logger = logging.getLogger(__name__)

# 字幕条画布：与交付宽度一致（1080），高度只覆盖底部字幕带
CAPTION_BAND_HEIGHT = 320
# 字幕离画面底部的距离。竖屏平台底部有大片 UI（账号名/文案/音乐条），
# 实测 150px 仍会被遮住一部分，用 260px 落在安全区内。
CAPTION_PADDING_BOTTOM = 260
DEFAULT_VIDEO_WIDTH = DELIVERY_SIZE[0]
DEFAULT_VIDEO_HEIGHT = DELIVERY_SIZE[1]


def estimate_caption_lines(
    text: str,
    style: "CaptionStyle",
    *,
    width: int,
) -> int:
    """估算一条字幕在实际画布上占几行。

    中文字宽 ≈ font_size，ASCII/数字 ≈ 0.55×font_size —— 只需够算换行行数，
    真正换行由 Chrome/CSS 做。
    """
    s = (text or "").strip()
    if not s:
        return 0
    capacity = min(style.max_width_px, width)
    used = 0.0
    lines = 1
    for ch in s:
        w = style.font_size if ord(ch) > 0x2E7F else style.font_size * 0.55
        if used + w > capacity:
            lines += 1
            used = w
        else:
            used += w
    return lines


def caption_band_height_for(
    captions: list["Caption"],
    style: "CaptionStyle",
    *,
    width: int,
    padding_bottom: int = CAPTION_PADDING_BOTTOM,
    min_band: int = CAPTION_BAND_HEIGHT,
    tail_margin: int = 28,
) -> int:
    """按最长的一条字幕算条带高度（所有字幕共用，否则 overlay 的 y 不一致会裁）。

    **踩过的坑（实测 2026-09）**：条带写死 320 而 `padding_bottom` 是 260，只剩 60px
    可用高度 —— 单行 52px 字就顶到裁切线，**两行以上只剩最后一行底部**。成片里字幕
    会变成「一家。」这种残句，**而 SRT 文件里是全句**，所以极难发现。
    """
    if not captions:
        return min_band
    worst = max(estimate_caption_lines(c.text, style, width=width) for c in captions)
    worst = max(1, worst)
    needed = (
        padding_bottom
        + int(round(worst * style.font_size * style.line_height))
        + tail_margin
    )
    return max(min_band, needed)


class CaptionError(ValueError):
    """字幕参数或时间轴非法。"""


@dataclass(frozen=True)
class CaptionStyle:
    """字幕视觉风格。全部字段最终落到 CSS。"""

    name: str
    display_name: str
    font_size: int = 52
    font_weight: int = 600
    color: str = "#ffffff"
    stroke_px: int = 6
    stroke_color: str = "rgba(0,0,0,.72)"
    shadow: str = "0 2px 10px rgba(0,0,0,.55)"
    font_family: str = '"Hiragino Sans GB","STHeiti","PingFang SC",sans-serif'
    max_width_px: int = 920
    line_height: float = 1.34


CAPTION_STYLES: dict[str, CaptionStyle] = {
    # 影视标准：白字 + 黑描边。默认用这个
    "film_standard": CaptionStyle(
        name="film_standard",
        display_name="影视标准（白字黑边）",
    ),
    # 前 3 秒钩子：更大更粗，抓完播
    "hook_bold": CaptionStyle(
        name="hook_bold",
        display_name="钩子加粗（前 3 秒）",
        font_size=62,
        font_weight=800,
        stroke_px=8,
        max_width_px=960,
    ),
    "hongguo": CaptionStyle(
        name="hongguo",
        display_name="红果正片（大字黑边，避开底部按钮）",
        font_size=64,
        font_weight=800,
        stroke_px=8,
        max_width_px=960,
    ),
    # 柔和：细描边、宋体质感，配中式田园/治愈
    "soft_gentle": CaptionStyle(
        name="soft_gentle",
        display_name="柔和（田园/治愈）",
        font_size=50,
        font_weight=500,
        stroke_px=4,
        stroke_color="rgba(0,0,0,.55)",
        shadow="0 3px 14px rgba(0,0,0,.6)",
        font_family='"Songti SC","STSong","Hiragino Sans GB",serif',
    ),
}

DEFAULT_CAPTION_STYLE = "film_standard"


@dataclass
class Caption:
    """一条字幕。start/end 是相对成片的秒数。"""

    text: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def resolve_caption_style(name: str | None) -> CaptionStyle:
    key = (name or "").strip() or DEFAULT_CAPTION_STYLE
    style = CAPTION_STYLES.get(key)
    if style is None:
        raise CaptionError(
            f"未知字幕风格: {key!r}，可选: {', '.join(CAPTION_STYLES)}"
        )
    return style


def list_caption_styles() -> list[dict]:
    return [
        {"name": s.name, "display_name": s.display_name, "font_size": s.font_size}
        for s in CAPTION_STYLES.values()
    ]


def captions_from_shots(shots: list[dict], *, min_duration: float = 0.6) -> list[Caption]:
    """从分镜列表生成字幕时间轴。

    每镜一条字幕，起点按前序镜时长累加。镜时长缺失或为负时用 0 兜底
    （宁可字幕不显示，也不要时间轴倒挂）。
    """
    captions: list[Caption] = []
    cursor = 0.0
    for shot in shots:
        raw = shot.get("duration")
        try:
            dur = float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            dur = 0.0
        if dur < 0:
            dur = 0.0
        text = str(shot.get("caption") or shot.get("narration") or "").strip()
        if text and dur >= min_duration:
            captions.append(Caption(text=text, start=cursor, end=cursor + dur))
        cursor += dur
    return captions


def validate_captions(captions: list[Caption]) -> None:
    """时间轴必须单调且不自相重叠 —— overlay 的 enable 表达式重叠会叠字。"""
    prev_end = 0.0
    for i, cap in enumerate(captions, start=1):
        if not cap.text.strip():
            raise CaptionError(f"第 {i} 条字幕文本为空")
        if cap.start < 0 or cap.end < 0:
            raise CaptionError(f"第 {i} 条字幕时间为负: {cap.start}-{cap.end}")
        if cap.end <= cap.start:
            raise CaptionError(
                f"第 {i} 条字幕结束时间不晚于开始时间: {cap.start}-{cap.end}"
            )
        if cap.start < prev_end - 1e-6:
            raise CaptionError(
                f"第 {i} 条字幕与上一条重叠（上一条 {prev_end:.3f}s 结束，"
                f"本条 {cap.start:.3f}s 开始）"
            )
        prev_end = cap.end


def build_caption_html(
    caption: Caption,
    style: CaptionStyle,
    *,
    width: int = DEFAULT_VIDEO_WIDTH,
    band_height: int = CAPTION_BAND_HEIGHT,
    padding_bottom: int = CAPTION_PADDING_BOTTOM,
) -> str:
    """生成单条字幕的透明底 HTML。纯函数，可单测。"""
    text = html_mod.escape(caption.text.strip())
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{{margin:0;padding:0;background:transparent;
width:{width}px;height:{band_height}px;overflow:hidden}}
.wrap{{width:{width}px;height:{band_height}px;display:flex;align-items:flex-end;
justify-content:center;padding-bottom:{padding_bottom}px;box-sizing:border-box}}
.cap{{max-width:{style.max_width_px}px;font-family:{style.font_family};
font-size:{style.font_size}px;font-weight:{style.font_weight};color:{style.color};
text-align:center;line-height:{style.line_height};
-webkit-text-stroke:{style.stroke_px}px {style.stroke_color};
paint-order:stroke fill;text-shadow:{style.shadow};
white-space:pre-wrap;word-break:break-word}}
</style></head><body><div class="wrap"><div class="cap">{text}</div></div></body></html>
"""


async def render_caption_png(
    caption: Caption,
    out_path: Path,
    *,
    style: CaptionStyle | None = None,
    width: int = DEFAULT_VIDEO_WIDTH,
    band_height: int = CAPTION_BAND_HEIGHT,
    padding_bottom: int = CAPTION_PADDING_BOTTOM,
    timeout: float = 30.0,
) -> Path:
    """用 Chrome headless 把一条字幕渲成透明 PNG。"""
    st = style or CAPTION_STYLES[DEFAULT_CAPTION_STYLE]
    chrome = find_chrome_executable()
    if not chrome:
        raise CaptionError(
            "未找到 Chrome/Chromium，无法渲染字幕（本机 ffmpeg 也缺 libass，"
            "所以没有可用的字幕方案）。请安装 Chrome 后重试。"
        )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    html_path = out_path.with_suffix(".html")
    html_path.write_text(
        build_caption_html(
            caption, st, width=width, band_height=band_height,
            padding_bottom=padding_bottom,
        ),
        encoding="utf-8",
    )

    cmd = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--default-background-color=00000000",  # 关键：输出 RGBA 透明
        f"--window-size={width},{band_height}",
        f"--screenshot={out_path}",
        html_path.resolve().as_uri(),
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise CaptionError(f"字幕截图超时（>{timeout:.0f}s）: {caption.text[:20]}")
    if proc.returncode != 0 or not out_path.exists():
        detail = (stderr or stdout or b"").decode("utf-8", errors="ignore")[-400:]
        raise CaptionError(f"字幕截图失败: {detail}")
    return out_path


def build_overlay_complex(
    count: int,
    captions: list[Caption],
    *,
    band_height: int = CAPTION_BAND_HEIGHT,
    video_height: int = DEFAULT_VIDEO_HEIGHT,
    base_label: str = "0:v",
) -> str:
    """构造分时叠加的 filter_complex。纯函数，可单测。

    输入约定：`base_label` 是底片标签（默认 `[0:v]`，归一化后传自定义标签），
    `[1:v]..[N:v]` 依次是各条字幕 PNG。输出：`[vout]`。
    """
    if count <= 0:
        raise CaptionError("没有字幕可叠加")
    if count != len(captions):
        raise CaptionError(
            f"字幕图数量({count}) 与字幕条数({len(captions)}) 不一致"
        )
    y = video_height - band_height
    if y < 0:
        raise CaptionError(
            f"字幕带({band_height}) 高于画面({video_height})，无法定位"
        )

    parts: list[str] = []
    prev = base_label
    for i, cap in enumerate(captions, start=1):
        label = "vout" if i == count else f"v{i}"
        enable = f"between(t,{cap.start:.3f},{cap.end:.3f})"
        parts.append(
            f"[{prev}][{i}:v]overlay=0:{y}:enable='{enable}'[{label}]"
        )
        prev = label
    return ";".join(parts)


async def probe_video_size(path: Path) -> tuple[int, int]:
    """读实际画面尺寸 —— 字幕 overlay 的 y 坐标依赖它，不能假设输入已归一。"""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    text = (out or b"").decode().strip()
    if proc.returncode != 0 or "x" not in text:
        detail = (err or b"").decode(errors="ignore")[-200:]
        raise CaptionError(f"无法读取视频尺寸: {path.name} {detail}")
    w, h = text.split("x")[:2]
    return int(w), int(h)


async def burn_captions(
    src: Path,
    dst: Path,
    captions: list[Caption],
    *,
    style: str | None = None,
    work_dir: Path | None = None,
    width: int = DEFAULT_VIDEO_WIDTH,
    band_height: int = CAPTION_BAND_HEIGHT,
    video_height: int = DEFAULT_VIDEO_HEIGHT,
    padding_bottom: int = CAPTION_PADDING_BOTTOM,
    crf: str = "18",
    maxrate: str = "12M",
    bufsize: str = "24M",
) -> Path:
    """把字幕烧进成片。无字幕时退化为直接复制（不重编码）。"""
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        raise CaptionError(f"源文件不存在: {src}")
    if src.resolve() == dst.resolve():
        raise CaptionError("src 与 dst 不能是同一个文件")

    dst.parent.mkdir(parents=True, exist_ok=True)

    if not captions:
        logger.info("burn_captions: 无字幕，直接复制到 %s", dst.name)
        await run_ffmpeg(["-i", str(src), "-c", "copy", str(dst)])
        return dst

    validate_captions(captions)
    st = resolve_caption_style(style)
    work = Path(work_dir) if work_dir else dst.parent / f"{dst.stem}_captions"
    work.mkdir(parents=True, exist_ok=True)

    # 条带高度必须按最长的一条字幕算：写死 320 而 padding_bottom=260 时只剩 60px，
    # 两行以上的字幕会被裁成残句（成片里剩「一家。」，SRT 里却是全句）。
    band = caption_band_height_for(
        captions, st, width=width,
        padding_bottom=padding_bottom, min_band=band_height,
    )

    # 字幕坐标是按交付画布算死的，输入必须归一，否则字幕错位/被裁
    src_w, src_h = await probe_video_size(src)
    target = (width, video_height)
    normalize = (src_w, src_h) != target
    if normalize:
        logger.info(
            "burn_captions: 输入 %dx%d != 交付 %dx%d，先归一化",
            src_w, src_h, *target,
        )

    pngs: list[Path] = []
    for i, cap in enumerate(captions, start=1):
        png = await render_caption_png(
            cap, work / f"cap_{i:02d}.png",
            style=st, width=width, band_height=band,
            padding_bottom=padding_bottom,
        )
        pngs.append(png)

    if normalize:
        base_label = "base"
        prefix = (
            f"[0:v]{delivery_scale_pad_filter(width, video_height)}[{base_label}];"
        )
    else:
        base_label = "0:v"
        prefix = ""
    complex_filter = prefix + build_overlay_complex(
        len(pngs), captions, band_height=band,
        video_height=video_height, base_label=base_label,
    )

    args: list[str] = ["-i", str(src)]
    for png in pngs:
        args += ["-i", str(png)]
    args += [
        "-filter_complex", complex_filter,
        "-map", "[vout]",
    ]
    if await has_audio_stream(src):
        args += ["-map", "0:a", "-c:a", "copy"]
    args += [
        "-c:v", "libx264",
        "-preset", "slow",
        "-tune", "film",
        "-crf", crf,
        "-maxrate", maxrate,
        "-bufsize", bufsize,
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(dst),
    ]
    await run_ffmpeg(args)
    logger.info(
        "burn_captions: %s -> %s (%d 条字幕, style=%s)",
        src.name, dst.name, len(captions), st.name,
    )
    return dst
