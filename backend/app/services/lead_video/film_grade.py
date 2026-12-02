"""影视化后处理链 —— 单条引流视频的「逼近电视剧」画质层。

为什么单独成层
--------------
Provider（Agnes / Wan3 / Kling / 即梦…）只负责把**内容**生成对：构图对、动作对、
人脸不崩。但"像电视剧"取决于 provider **管不到**的四件事：

  1. 帧率统一 —— 不同 provider 出 24fps / 30fps 混着，拼在一起就是"AI 拼接感"
  2. 色调统一 —— 每段 i2v 独立调色，镜头之间色温一跳，观众立刻出戏
  3. 质感统一 —— 电视剧有胶片颗粒 + 轻微暗角 + 镜头锐度，AI 原生输出是"数码干净感"
  4. 码率与色深 —— 默认 libx264 CRF≈23 明显过压，暗部糊成块

所以这一层放在**合成之后、交付之前**，对整条片子做一次统一处理。
它不改变内容，只改变"看起来是不是用摄影机拍的"。

四个 preset 对应四类引流题材，参数都在 `FILM_PRESETS` 里显式可调。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..media.ffmpeg import has_audio_stream, run_ffmpeg

logger = logging.getLogger(__name__)

# 交付画布：竖屏 1080×1920（和项目其余部分一致，见 media/constants.py）
DELIVERY_SIZE: tuple[int, int] = (1080, 1920)
# 电影帧率。电视剧/电影是 24fps，不是 30/60 —— 这一条对"像剧"的贡献被严重低估。
CINEMA_FPS = 24
# CRF 18 是项目其余链路的基准。影视化层**不能**用 16：
# 实测 CRF16 + noise 颗粒会把码率顶到 113-134 Mbps（4 秒 66 MB），颗粒是随机噪声、
# x264 无法预测，CRF 越低越浪费。用 18 + `-tune film` + 码率上限才是正解。
FILM_CRF = "18"
FILM_PRESET_X264 = "slow"
# x264 专门为胶片颗粒/细节优化的 tune：保留颗粒观感但显著压住码率。
FILM_TUNE = "film"
# 交付码率上限（竖屏 1080×1920@24fps 的投放安全区：8–16 Mbps）
FILM_MAXRATE = "12M"
FILM_BUFSIZE = "24M"


def delivery_scale_pad_filter(
    width: int = DELIVERY_SIZE[0], height: int = DELIVERY_SIZE[1]
) -> str:
    """把任意输入归一到交付画布（等比缩小 + 居中补黑边）。

    `lead_video` 的两个后处理层（film_grade / subtitles_overlay）共用这一段：
    字幕 overlay 的 y 坐标是按交付高度算死的，输入尺寸不归一就会错位
    （实测：1024×1792 的输入按 1920 算 y → 字幕条底部被裁、字幕贴死画面底沿）。
    """
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
    )


@dataclass(frozen=True)
class FilmPreset:
    """一套影视化参数。所有字段都是 ffmpeg 滤镜片段，空串表示跳过该环节。"""

    name: str
    display_name: str
    usage: str  # 什么题材用它
    eq: str = ""
    colorbalance: str = ""
    curves: str = ""
    unsharp: str = "5:5:0.35:5:5:0.0"
    noise: str = "alls=5:allf=t"
    vignette: str = "PI/5.0"

    def filter_chain(
        self,
        *,
        fps: int = CINEMA_FPS,
        size: tuple[int, int] = DELIVERY_SIZE,
    ) -> str:
        """按「画质无损顺序」拼滤镜链。

        顺序是刻意的，不要随意调整：
          缩放 → 对比/饱和 → 色彩分离 → 曲线 → 锐化 → 暗角 → 颗粒 → 帧率
        颗粒放最后，否则被后面的锐化/缩放抹平；暗角在颗粒之前，
        这样颗粒能盖在暗角上（真实胶片就是这样）。

        `size` 默认竖屏 1080×1920（项目主交付画幅）。**横屏片必须显式传
        `(1920, 1080)`** —— 否则横屏内容会被塞进竖屏框，上下两条大黑边。
        """
        parts: list[str] = []
        parts.append(delivery_scale_pad_filter(*size))
        if self.eq:
            parts.append(f"eq={self.eq}")
        if self.colorbalance:
            parts.append(f"colorbalance={self.colorbalance}")
        if self.curves:
            parts.append(f"curves={self.curves}")
        if self.unsharp:
            parts.append(f"unsharp={self.unsharp}")
        if self.vignette:
            parts.append(f"vignette={self.vignette}")
        if self.noise:
            parts.append(f"noise={self.noise}")
        parts.append(f"fps={fps}")
        parts.append("format=yuv420p")
        return ",".join(parts)


# ── Preset 表 ──
# 调色逻辑说明（都用参数化滤镜，不依赖 .cube 文件，零外部资产）：
#   colorbalance 的 rs/gs/bs = 阴影, rm/gm/bm = 中间调, rh/gh/bh = 高光, 范围 -1..1
#   curves 用自定义控制点而非 preset，是为了能精确"提黑"（0.25→0.22）而不是整体压暗
FILM_PRESETS: dict[str, FilmPreset] = {
    # 中式田园 / 情感 / 治愈 —— 暖褐、低饱和、颗粒细腻
    "cinematic_warm": FilmPreset(
        name="cinematic_warm",
        display_name="电影暖褐（中式田园/情感）",
        usage="中式田园、岁月静好、亲情、治愈系",
        eq="contrast=1.06:saturation=0.93:brightness=-0.008:gamma=1.02",
        colorbalance=(
            "rs=-0.020:bs=0.040:rm=0.010:gm=0.005:bm=-0.015:rh=0.030:gh=0.010:bh=-0.030"
        ),
        curves=(
            "all='0/0 0.25/0.215 0.5/0.505 0.75/0.785 1/1'"
        ),
        noise="alls=7:allf=t",
        vignette="PI/4.6",
    ),
    # 都市 / 悬疑 / 逆袭 —— 青橙、高对比、颗粒偏粗
    "cinematic_teal": FilmPreset(
        name="cinematic_teal",
        display_name="电影青橙（都市/悬疑）",
        usage="都市逆袭、悬疑、商战、强钩子开头",
        eq="contrast=1.10:saturation=0.88:brightness=-0.012",
        colorbalance=(
            "rs=-0.030:bs=0.060:rm=-0.005:bm=0.010:rh=0.045:gh=0.015:bh=-0.045"
        ),
        curves="all='0/0 0.22/0.18 0.5/0.51 0.78/0.82 1/1'",
        noise="alls=6:allf=t",
        vignette="PI/4.2",
    ),
    # 水墨 / 国风 / 武侠 —— 低饱和接近墨色、颗粒最重（纸感）
    "cinematic_ink": FilmPreset(
        name="cinematic_ink",
        display_name="水墨国风（武侠/古风）",
        usage="国风、武侠、水墨意境、文化类引流",
        eq="contrast=1.04:saturation=0.74:gamma=1.03",
        colorbalance="bs=0.045:bm=0.025:bh=0.010",
        curves="all='0/0 0.28/0.24 0.5/0.50 0.74/0.78 1/1'",
        unsharp="5:5:0.2:5:5:0.0",
        noise="alls=9:allf=t",
        vignette="PI/5.2",
    ),
    # 通用纪实 —— 几乎不干预，只统一帧率/颗粒/码率
    "cinematic_natural": FilmPreset(
        name="cinematic_natural",
        display_name="近自然（通用/纪实）",
        usage="不确定题材时的安全默认；也用于对比基线",
        eq="contrast=1.03:saturation=0.97",
        colorbalance="",
        curves="",
        noise="alls=4:allf=t",
        vignette="PI/5.6",
    ),
}

DEFAULT_FILM_PRESET = "cinematic_warm"


class FilmGradeError(ValueError):
    """影视化参数非法。"""


def list_presets() -> list[dict]:
    """给前端下拉框用。"""
    return [
        {
            "name": p.name,
            "display_name": p.display_name,
            "usage": p.usage,
        }
        for p in FILM_PRESETS.values()
    ]


def resolve_preset(name: str | None) -> FilmPreset:
    key = (name or "").strip() or DEFAULT_FILM_PRESET
    preset = FILM_PRESETS.get(key)
    if preset is None:
        raise FilmGradeError(
            f"未知影视化 preset: {key!r}，可选: {', '.join(FILM_PRESETS)}"
        )
    return preset


def build_film_filter(
    preset_name: str | None = None,
    *,
    fps: int = CINEMA_FPS,
    size: tuple[int, int] = DELIVERY_SIZE,
    extra_filters: str = "",
) -> str:
    """返回可直接塞进 `-vf` 的滤镜链字符串。纯函数，可单测。

    `size` 默认竖屏 1080×1920；横屏交付传 `(1920, 1080)`。
    """
    if fps <= 0:
        raise FilmGradeError(f"fps 必须为正，收到 {fps}")
    chain = resolve_preset(preset_name).filter_chain(fps=fps, size=size)
    extra = (extra_filters or "").strip().strip(",")
    if extra:
        # extra 插在帧率之前，保证最终的 fps/format 一定是最后两步
        marker = f",fps={fps},format=yuv420p"
        if marker in chain:
            chain = chain.replace(marker, f",{extra}{marker}")
        else:
            chain = f"{chain},{extra}"
    return chain


async def apply_film_grade(
    src: Path,
    dst: Path,
    *,
    preset: str | None = None,
    fps: int = CINEMA_FPS,
    size: tuple[int, int] = DELIVERY_SIZE,
    crf: str = FILM_CRF,
    x264_preset: str = FILM_PRESET_X264,
    tune: str = FILM_TUNE,
    maxrate: str = FILM_MAXRATE,
    bufsize: str = FILM_BUFSIZE,
    audio_bitrate: str = "192k",
) -> Path:
    """把一段成片过一遍影视化链。

    - 视频：重编码（唯一一处"故意"的重编码），CRF 18 + slow + `-tune film`
    - 码率：**必须设上限**。颗粒（noise 滤镜）是随机噪声，不设 maxrate 时实测会顶到
      113-134 Mbps（4 秒 66 MB），平台侧直接判废。默认 12M/24M。
    - 音频：**原样 copy**，绝不二次编码（音质是引流视频留存的一部分）
    - 无音轨时不强塞静音轨，保持 `-an` 语义
    """
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        raise FilmGradeError(f"源文件不存在: {src}")
    if src.resolve() == dst.resolve():
        raise FilmGradeError("src 与 dst 不能是同一个文件（会边读边写损坏成片）")

    dst.parent.mkdir(parents=True, exist_ok=True)
    vf = build_film_filter(preset, fps=fps, size=size)
    has_audio = await has_audio_stream(src)

    args: list[str] = [
        "-i", str(src),
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", x264_preset,
        "-tune", tune,
        "-crf", str(crf),
        "-maxrate", maxrate,
        "-bufsize", bufsize,
        "-profile:v", "high",
        "-level", "4.2",
        "-pix_fmt", "yuv420p",
    ]
    if has_audio:
        args += ["-c:a", "copy"]
    else:
        args += ["-an"]
    args += ["-movflags", "+faststart", str(dst)]

    await run_ffmpeg(args)
    logger.info(
        "film_grade: %s -> %s (preset=%s fps=%s size=%sx%s crf=%s tune=%s maxrate=%s audio=%s)",
        src.name, dst.name, preset or DEFAULT_FILM_PRESET, fps, size[0], size[1],
        crf, tune, maxrate, "copy" if has_audio else "none",
    )
    return dst
