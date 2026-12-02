"""在镜头起始处叠加场景标题与动作说明。

标题卡固定在画面左上方，底部预留给对白字幕。纪录片样式的标题位置和色条
参考了 Arvin Lab 古代婚礼短片的画面布局。传入本项目的标题、说明和起止时间，
Chrome 渲染带透明通道的图层，再由 FFmpeg 在调色完成后叠加。
"""

from __future__ import annotations

import asyncio
import html as html_mod
import logging
from dataclasses import dataclass
from pathlib import Path

from ..ai_video.html_slide import find_chrome_executable
from ..media.ffmpeg import probe_duration, run_ffmpeg
from .film_grade import delivery_scale_pad_filter

logger = logging.getLogger(__name__)

# 标题卡画布：整幅宽度 × 顶部条带高度（只在顶部条带内绘制，其余透明）
TITLE_BAND_HEIGHT = 400
# 字号/内边距的参考宽度：横屏 1920 画布会自动按 1920/1080 放大，字形比例与竖屏一致
REFERENCE_WIDTH = 1080
DEFAULT_TITLE_STYLE = "documentary"


class TitleCardError(ValueError):
    """标题卡参数或时间轴非法。"""


@dataclass(frozen=True)
class TitleCardStyle:
    """标题卡视觉风格。全部字段最终落到 CSS。"""

    name: str
    display_name: str
    title_size: int = 68
    title_weight: int = 700
    subtitle_size: int = 38
    subtitle_weight: int = 400
    color: str = "#ffffff"
    subtitle_color: str = "rgba(255,255,255,.88)"
    stroke_px: int = 6
    stroke_color: str = "rgba(0,0,0,.75)"
    shadow: str = "0 3px 16px rgba(0,0,0,.6)"
    accent_color: str = "#c8362f"
    accent_width: int = 9
    letter_spacing: str = "0.08em"
    padding_left: int = 72
    padding_top: int = 64
    gap: int = 14
    max_width_px: int = 1180
    font_family: str = '"Songti SC","STSong","Hiragino Sans GB",serif'


TITLE_CARD_STYLES: dict[str, TitleCardStyle] = {
    # 纪录片样式使用宋体与竖向强调色。
    "documentary": TitleCardStyle(
        name="documentary",
        display_name="纪录片（宋体+朱红竖条）",
    ),
    # 无衬线 + 更大字：前 3 秒抓眼球
    "hook": TitleCardStyle(
        name="hook",
        display_name="钩子（无衬线大字）",
        title_size=84,
        title_weight=800,
        subtitle_size=42,
        accent_width=12,
        font_family='"Hiragino Sans GB","STHeiti","PingFang SC",sans-serif',
    ),
    # 极简：只留主标题，细描边
    "minimal": TitleCardStyle(
        name="minimal",
        display_name="极简（细描边）",
        title_size=58,
        title_weight=600,
        stroke_px=3,
        stroke_color="rgba(0,0,0,.6)",
        accent_width=5,
    ),
}


def resolve_title_style(name: str | None) -> TitleCardStyle:
    key = (name or "").strip()
    if not key:
        return TITLE_CARD_STYLES[DEFAULT_TITLE_STYLE]
    if key not in TITLE_CARD_STYLES:
        raise TitleCardError(
            f"未知标题卡风格 {key!r}，可选：{', '.join(TITLE_CARD_STYLES)}"
        )
    return TITLE_CARD_STYLES[key]


def list_title_styles() -> list[dict]:
    return [
        {"name": s.name, "display_name": s.display_name}
        for s in TITLE_CARD_STYLES.values()
    ]


@dataclass
class TitleCard:
    """一条标题卡。start/end 是相对成片的秒数。"""

    title: str
    subtitle: str = ""
    start: float = 0.0
    end: float = 4.0

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def title_cards_from_shots(
    shots: list[dict],
    *,
    durations: list[float] | None = None,
    default_duration: float = 4.0,
    min_duration: float = 0.8,
    min_shot_duration: float = 0.6,
) -> list[TitleCard]:
    """从分镜列表生成标题卡时间轴。

    取字段优先级：
      1. `shot["title_card"]` = {"title": ..., "subtitle": ...}
      2. `shot["scene_title"]` + `shot["scene_desc"]`
      3. `shot["title"]`
    都没有 → 该镜不出卡（不要硬编「第N镜」，那是噪音）。

    `durations` 用于覆盖分镜上的 `duration` 字段 —— compose 里实际镜长由 **TTS 配音
    时长**决定（`max(MIN_VISUAL_DUR, voice_dur + head_pad + tail_pad)`），
    直接读 `shot["duration"]` 会让标题卡时间轴和画面错位。
    """
    cards: list[TitleCard] = []
    cursor = 0.0
    for idx, shot in enumerate(shots):
        if durations is not None and idx < len(durations):
            try:
                dur = max(0.0, float(durations[idx]))
            except (TypeError, ValueError):
                dur = 0.0
        else:
            raw_dur = shot.get("duration")
            try:
                dur = float(raw_dur) if raw_dur is not None else 0.0
            except (TypeError, ValueError):
                dur = 0.0
            dur = max(0.0, dur)

        title = ""
        subtitle = ""
        tc = shot.get("title_card")
        if isinstance(tc, dict):
            title = str(tc.get("title") or "").strip()
            subtitle = str(tc.get("subtitle") or "").strip()
        if not title:
            title = str(shot.get("scene_title") or shot.get("title") or "").strip()
            subtitle = subtitle or str(shot.get("scene_desc") or "").strip()

        if title and dur >= min_shot_duration:
            span = min(max(default_duration, min_duration), dur)
            cards.append(
                TitleCard(
                    title=title,
                    subtitle=subtitle,
                    start=cursor,
                    end=cursor + span,
                )
            )
        cursor += dur
    return cards


def validate_title_cards(cards: list[TitleCard]) -> None:
    """时间轴必须单调且不自相重叠 —— overlay 的 enable 表达式重叠会叠字。"""
    prev_end = 0.0
    for i, card in enumerate(cards, start=1):
        if not card.title.strip():
            raise TitleCardError(f"第 {i} 条标题卡主标题为空")
        if card.start < 0 or card.end < 0:
            raise TitleCardError(f"第 {i} 条标题卡时间为负: {card.start}-{card.end}")
        if card.end <= card.start:
            raise TitleCardError(
                f"第 {i} 条标题卡结束不晚于开始: {card.start}-{card.end}"
            )
        if card.start < prev_end - 1e-6:
            raise TitleCardError(
                f"第 {i} 条标题卡与上一条重叠（上一条 {prev_end:.3f}s 结束，"
                f"本条 {card.start:.3f}s 开始）"
            )
        prev_end = card.end


def build_title_html(
    card: TitleCard,
    style: TitleCardStyle,
    *,
    width: int = 1920,
    band_height: int = TITLE_BAND_HEIGHT,
    scale: float | None = None,
) -> str:
    """生成单条标题卡的透明底 HTML（左上定位）。纯函数，可单测。

    `scale` 缺省按 `width / REFERENCE_WIDTH` 自动推导 —— 横屏 1920 画布上的
    68px 主标题和竖屏 1080 画布上的 38px 视觉比例一致，不用为横竖各出一套样式。
    """
    s = scale if scale is not None else max(0.5, width / REFERENCE_WIDTH)

    def px(v: float) -> int:
        return max(1, int(round(v * s)))

    title = html_mod.escape(card.title.strip())
    subtitle = html_mod.escape(card.subtitle.strip())
    sub_block = (
        f'<div class="s">{subtitle}</div>' if subtitle else ""
    )
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{{margin:0;padding:0;background:transparent;
width:{width}px;height:{band_height}px;overflow:hidden}}
.card{{width:{width}px;height:{band_height}px;display:flex;align-items:flex-start;
box-sizing:border-box;padding:{px(style.padding_top)}px {px(style.padding_left)}px 0 {px(style.padding_left)}px}}
.bar{{width:{px(style.accent_width)}px;align-self:stretch;background:{style.accent_color};
margin-right:{px(22)}px;border-radius:2px;box-shadow:0 0 12px rgba(0,0,0,.35)}}
.txt{{max-width:{px(style.max_width_px)}px}}
.t{{font-family:{style.font_family};font-size:{px(style.title_size)}px;
font-weight:{style.title_weight};color:{style.color};letter-spacing:{style.letter_spacing};
line-height:1.18;-webkit-text-stroke:{px(style.stroke_px)}px {style.stroke_color};
paint-order:stroke fill;text-shadow:{style.shadow};white-space:pre-wrap}}
.s{{margin-top:{px(style.gap)}px;font-family:{style.font_family};
font-size:{px(style.subtitle_size)}px;font-weight:{style.subtitle_weight};
color:{style.subtitle_color};letter-spacing:0.04em;line-height:1.32;
-webkit-text-stroke:{px(max(1, style.stroke_px - 4))}px {style.stroke_color};
paint-order:stroke fill;text-shadow:{style.shadow};white-space:pre-wrap}}
</style></head><body><div class="card"><div class="bar"></div>
<div class="txt"><div class="t">{title}</div>{sub_block}</div></div></body></html>
"""


async def render_title_png(
    card: TitleCard,
    out_path: Path,
    *,
    style: TitleCardStyle | None = None,
    width: int = 1920,
    band_height: int = TITLE_BAND_HEIGHT,
    scale: float | None = None,
    timeout: float = 30.0,
) -> Path:
    """用 Chrome headless 把一条标题卡渲成透明 PNG。"""
    st = style or TITLE_CARD_STYLES[DEFAULT_TITLE_STYLE]
    chrome = find_chrome_executable()
    if not chrome:
        raise TitleCardError(
            "未找到 Chrome/Chromium，无法渲染标题卡（本机 ffmpeg 也缺 libass/drawtext）。"
        )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    html_path = out_path.with_suffix(".html")
    html_path.write_text(
        build_title_html(
            card, st, width=width, band_height=band_height, scale=scale,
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
        raise TitleCardError(f"标题卡截图超时（>{timeout:.0f}s）: {card.title[:20]}")
    if proc.returncode != 0 or not out_path.exists():
        detail = (stderr or stdout or b"").decode("utf-8", errors="ignore")[-400:]
        raise TitleCardError(f"标题卡截图失败: {detail}")
    return out_path


def build_title_overlay_complex(
    count: int,
    cards: list[TitleCard],
    *,
    band_height: int = TITLE_BAND_HEIGHT,
    video_height: int = 1080,
    base_label: str = "0:v",
) -> str:
    """构造分时叠加标题卡的 filter_complex。纯函数，可单测。

    输入约定：`base_label` 是底片标签，`[1:v]..[N:v]` 依次是各条标题卡 PNG。
    标题卡 PNG 与画面同宽、只占顶部 band，所以 overlay 定位固定 `0:0`。
    输出：`[vout]`。
    """
    if count <= 0:
        raise TitleCardError("没有标题卡可叠加")
    if count != len(cards):
        raise TitleCardError(f"标题卡图数量({count}) 与卡片数({len(cards)}) 不一致")
    if band_height > video_height:
        raise TitleCardError(
            f"标题卡带({band_height}) 高于画面({video_height})，无法定位"
        )

    parts: list[str] = []
    prev = base_label
    for i, card in enumerate(cards, start=1):
        label = "vout" if i == count else f"t{i}"
        enable = f"between(t,{card.start:.3f},{card.end:.3f})"
        parts.append(f"[{prev}][{i}:v]overlay=0:0:enable='{enable}'[{label}]")
        prev = label
    return ";".join(parts)


def build_sting_mix_filter(
    times: list[float],
    *,
    freq: int = 170,
    gain: float = 0.42,
    base_label: str = "0:a",
) -> str:
    """标题卡入场音（合成锣声）的 filter_complex。纯函数，可单测。

    每张卡的提示音由 lavfi 合成：正弦波提供低音，噪声提供金属音色，尾音随时间衰减。
    输入约定：`base_label` 是原音轨，`[1:a]..[N:a]` 依次是各声 sting。
    输出：`[aout]`。
    """
    if not times:
        raise TitleCardError("没有标题卡时间点可放 sting")
    parts: list[str] = []
    labels = [base_label]
    for i, t in enumerate(times, start=1):
        delay = max(0, int(round(float(t) * 1000)))
        parts.append(f"[{i}:a]volume={gain},adelay={delay}|{delay}[s{i}]")
        labels.append(f"[s{i}]")
    parts.append(
        f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:"
        "dropout_transition=0[astung]"
    )
    return ";".join(parts)


async def burn_title_cards(
    src: Path,
    dst: Path,
    cards: list[TitleCard],
    *,
    style: str | None = None,
    work_dir: Path | None = None,
    width: int = 1920,
    video_height: int = 1080,
    band_height: int = TITLE_BAND_HEIGHT,
    crf: str = "18",
    maxrate: str = "12M",
    bufsize: str = "24M",
) -> Path:
    """把标题卡烧进成片。无卡片时退化为直接复制（不重编码）。"""
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        raise TitleCardError(f"源文件不存在: {src}")
    if src.resolve() == dst.resolve():
        raise TitleCardError("src 与 dst 不能是同一个文件")

    dst.parent.mkdir(parents=True, exist_ok=True)

    if not cards:
        logger.info("burn_title_cards: 无标题卡，直接复制到 %s", dst.name)
        await run_ffmpeg(["-i", str(src), "-c", "copy", str(dst)])
        return dst

    validate_title_cards(cards)
    st = resolve_title_style(style)
    work = Path(work_dir) if work_dir else dst.parent / f"{dst.stem}_titles"
    work.mkdir(parents=True, exist_ok=True)

    # 条带高度按画布宽度等比放大，保证横屏 1920 上文字不被裁
    band = max(120, int(round(band_height * width / REFERENCE_WIDTH)))
    scale = max(0.5, width / REFERENCE_WIDTH)

    # 归一化到交付画布（标题卡坐标按画布算死，输入尺寸不一致会错位）
    normalized = work / "normalized.mp4"
    await run_ffmpeg([
        "-i", str(src),
        "-vf", delivery_scale_pad_filter(width, video_height),
        "-c:v", "libx264", "-preset", "medium", "-crf", crf,
        "-maxrate", maxrate, "-bufsize", bufsize,
        "-c:a", "copy",
        str(normalized),
    ])

    pngs: list[Path] = []
    for i, card in enumerate(cards, start=1):
        pngs.append(
            await render_title_png(
                card, work / f"title_{i:02d}.png",
                style=st, width=width, band_height=band, scale=scale,
            )
        )

    args: list[str] = ["-i", str(normalized)]
    for png in pngs:
        args += ["-i", str(png)]
    args += [
        "-filter_complex",
        build_title_overlay_complex(
            len(pngs), cards,
            band_height=band, video_height=video_height,
        ),
        "-map", "[vout]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "medium", "-crf", crf,
        "-maxrate", maxrate, "-bufsize", bufsize,
        "-c:a", "copy", "-movflags", "+faststart",
        str(dst),
    ]
    await run_ffmpeg(args)
    logger.info("burn_title_cards: 烧入 %d 张标题卡 → %s", len(pngs), dst.name)
    return dst


async def probe_duration_safe(path: Path) -> float:
    """容错读时长（burn 后用得到，失败返回 0）。"""
    try:
        return await probe_duration(path)
    except Exception:  # noqa: BLE001
        return 0.0
