"""成片**文件级**交付自检（交付前的"没有假动作"检查）。

为什么需要这一层
----------------
项目已有的质量层（`quality_report.build_comic_episode_quality` /
`delivery_score.comic_delivery_score`）全部基于 **DB 侧**数据：storyboard 行有没有、
provider 通不通、continuity 分够不够 —— 也就是"东西齐不齐"。

但"东西齐了"≠"成片能发"。2026-09-22 实测：一支 DB 全绿、ffprobe 全绿的 47s 成片，
**39–42s 连续 4 秒画面冻结**（占全片近静止帧 62%），原因是那一镜的首帧里没有可见的
运动主体，i2v 模型没东西可动。DB 侧看不见这件事，ffprobe 也看不见。

本模块只看**已落盘的 MP4 文件本身 + 渲染出的中间产物**，把四类静默失败变成数字：

===========  ==========================================  ============================
检查          静默失败的样子                                本模块的输出
===========  ==========================================  ============================
容器          画布/帧率/声道不对，"合法 mp4"照样出片          container + issues
响度          TTS 全失败→静音兜底，时长音轨都正常              loudness（含 true peak）
**死区**      某镜几乎不动，观感"就是图片在动"                per_second / low_motion_shots
字幕          残句（条带被裁）+ 平台底部 UI 遮挡                字幕墨水量 / 距底距离
===========  ==========================================  ============================

定位死区为什么要**逐秒**而不是全片平均：实测那支片全片近静止帧 12.6%，看着"有点多"；
逐秒剖面直接指出 111/179 帧挤在 39–42s 这 4 秒 —— 修复目标是"改镜 7"，
全片平均值给不了这个信息。

⚠️ 量响度必须用 `ebur128=framelog=verbose`。默认 framelog 会让 ebur128 刷出逐帧行
（`t: 0.0999  M:-120.7 S:-120.7  I: -70.0 LUFS ...`），第一帧在起始静音里 → 正则抓到
**-70.0** 这个假值。`media.loudness.measure_loudness` 用的就是 verbose，直接复用它。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..media.constants import DEFAULT_SUBTITLE_MARGIN_V
from ..media.ffmpeg import has_audio_stream
from ..media.loudness import measure_loudness

# ── 判定阈值 ──────────────────────────────────────────────────────────────
# 平台底部 UI 安全区（px）。竖屏 1080×1920 口径：抖音底部有文案/评论/按钮条，
# 字幕压进这个区间就会被遮。数值取自各家投放规范，按季度复核。
PLATFORM_SAFE_BOTTOM: dict[str, int] = {
    "douyin": 300,
    "kuaishou": 280,
    "xiaohongshu": 320,
    "bilibili": 200,
    "wechat_channels": 260,
}

LOUDNESS_MIN = -18.0        # 低于此值手机上听着偏轻
LOUDNESS_MAX = -12.0        # 高于此值容易削顶/平台降音量
MIN_VBITRATE_KBPS_1080 = 4000
MAX_STATIC_RATIO = 0.05     # 近静止帧占比上限（超过=图片轮播感）
DEAD_SECOND_RATIO = 0.15    # 逐秒帧差 < 峰值 15% 视为"几乎不动"的第一道判据
# 但只用相对阈值会在边界上误报：实测某片峰值 4.96 → 阈值 0.74，而镜1 的两秒是 0.65/0.70，
# 卡在线上被判死区（这一轮那镜根本没改动）。所以再加一道**绝对上限**。
# 取值依据是实测分布，不是拍脑袋：真冻结的秒是 **0.39–0.54**（横屏那支 4 秒死区），
# "慢但活着"的秒 ≥0.65；0.6 正好落在两者之间。
DEAD_SECOND_ABS_MAX = 0.6
MIN_CAPTION_INK = 0.0015    # 字幕 PNG 墨水绝对下限（低到这份上=整条被裁没了）
LOW_CAPTION_INK_RATIO = 0.25  # 低于"本集中位数 × 此比例"= 残句（剩三个字那种）
MAX_BAR_RATIO = 0.02        # 黑边占比上限（超过=画幅被强行归一）


@dataclass
class DeliveryIssue:
    code: str
    severity: str  # "block"（不能发）| "warn"（可发但该修）
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "severity": self.severity, "detail": self.detail}


@dataclass
class DeliveryQaReport:
    video: str
    platform: str = "douyin"
    container: dict = field(default_factory=dict)
    loudness: Optional[dict] = None
    motion: dict = field(default_factory=dict)
    bars: dict = field(default_factory=dict)
    captions: dict = field(default_factory=dict)
    issues: list[DeliveryIssue] = field(default_factory=list)

    @property
    def blocking(self) -> list[DeliveryIssue]:
        return [i for i in self.issues if i.severity == "block"]

    @property
    def warnings(self) -> list[DeliveryIssue]:
        return [i for i in self.issues if i.severity == "warn"]

    @property
    def grade(self) -> str:
        """A 全过 / B 只有 warn / C 有 block / D 有多个 block。"""
        nb = len(self.blocking)
        if nb == 0:
            return "A" if not self.warnings else "B"
        return "C" if nb == 1 else "D"

    @property
    def publishable(self) -> bool:
        return not self.blocking

    def to_dict(self) -> dict[str, Any]:
        return {
            "video": self.video,
            "platform": self.platform,
            "grade": self.grade,
            "publishable": self.publishable,
            "container": self.container,
            "loudness": self.loudness,
            "motion": self.motion,
            "bars": self.bars,
            "captions": self.captions,
            "issues": [i.to_dict() for i in self.issues],
        }

    def to_summary(self) -> dict[str, Any]:
        """瘦身版（给 compose 的 features 用）：不带逐秒数组，只留结论。"""
        m = self.motion or {}
        return {
            "grade": self.grade,
            "publishable": self.publishable,
            "lufs": (self.loudness or {}).get("integrated_lufs"),
            "static_ratio": m.get("static_ratio"),
            "dead_runs": m.get("dead_runs"),
            "low_motion_shots": m.get("low_motion_shots"),
            "issues": [i.to_dict() for i in self.issues],
        }


# ── 底层 ffmpeg 封装 ──────────────────────────────────────────────────────

async def _run(args: list[str], timeout: int = 1800) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:  # noqa: PERF203
        proc.kill()
        return ""
    return (out or b"").decode(errors="ignore") + (err or b"").decode(errors="ignore")


async def _probe(video: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(video),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    return json.loads(out.decode(errors="ignore") or "{}")


def _container_from_probe(info: dict) -> dict:
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = info.get("format", {})
    fps = 0.0
    rate = str(v.get("r_frame_rate") or "0/1")
    if "/" in rate:
        num, den = rate.split("/")
        fps = float(num) / float(den or 1)
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "fps": round(fps, 2),
        "vcodec": v.get("codec_name"),
        "nb_frames": int(v.get("nb_frames") or 0),
        "duration": round(float(fmt.get("duration") or 0), 2),
        "vbitrate_kbps": round(int(v.get("bit_rate") or 0) / 1000, 1),
        "acodec": a.get("codec_name"),
        "channels": int(a.get("channels") or 0),
        "size_mb": round(int(fmt.get("size") or 0) / 1024 / 1024, 2),
    }


# ── 四项检查 ──────────────────────────────────────────────────────────────

def dead_seconds_from(per_second: dict[int, float]) -> list[int]:
    """挑出"几乎不动"的秒。抽成纯函数是为了能对着阈值本身写单测。

    双判据（必须同时满足）：
      ① 相对：低于全片峰值 × `DEAD_SECOND_RATIO`
      ② 绝对：低于 `DEAD_SECOND_ABS_MAX`
    只用①会在边界上误报 —— 实测某片峰值 5.43（有个大运动的转场镜），阈值被抬到 0.81，
    而镜1 两秒 0.94/0.95 卡在线上被判死区；真冻死的秒是 0.39–0.54。
    """
    if not per_second:
        return []
    peak = max(per_second.values())
    thr = peak * DEAD_SECOND_RATIO
    return [s for s, v in sorted(per_second.items())
            if peak > 0 and v < thr and v < DEAD_SECOND_ABS_MAX]


async def measure_motion(video: Path, shot_durations: Optional[list[float]] = None) -> dict:
    """逐秒帧差剖面 + 近静止帧统计 + 按镜聚合的低运动镜号。

    返回：
      peak            峰值逐秒帧差
      per_second      秒 → 平均帧差
      dead_seconds    帧差 < 峰值 15% 的单秒（附在一次"死区"里更易读）
      dead_runs       连续"几乎不动"的秒区间 [(start, end), ...]，长度 ≥2 才算死区
      static_frames / static_ratio   近静止帧数与占比
      low_motion_shots  按 shot_durations 聚合后低于阈值的镜号（1 起）—— 修复目标
    """
    txt = await _run([
        "ffmpeg", "-v", "error", "-i", str(video),
        "-vf", "tblend=all_mode=difference,signalstats,metadata=print:file=-",
        "-an", "-f", "null", "-",
    ])
    buckets: dict[int, list[float]] = {}
    cur: Optional[float] = None
    for line in txt.splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if m:
            cur = float(m.group(1))
            continue
        m = re.search(r"YAVG=([\d.]+)", line)
        if m and cur is not None:
            buckets.setdefault(int(cur), []).append(float(m.group(1)))

    per_second = {k: round(statistics.mean(v), 3) for k, v in sorted(buckets.items())}
    peak = max(per_second.values()) if per_second else 0.0
    dead = dead_seconds_from(per_second)

    runs: list[list[int]] = []
    for s in dead:
        if runs and s == runs[-1][-1] + 1:
            runs[-1].append(s)
        else:
            runs.append([s])
    dead_runs = [[r[0], r[-1]] for r in runs if len(r) >= 2]

    # 近静止帧：与前一帧几乎相同（blackframe 口径）
    static_txt = await _run([
        "ffmpeg", "-v", "error", "-i", str(video),
        "-vf", "tblend=all_mode=difference,blackframe=amount=99:threshold=6,"
               "metadata=print:file=-",
        "-an", "-f", "null", "-",
    ])
    static_frames = sum(1 for line in static_txt.splitlines() if "blackframe" in line)
    total_frames = sum(len(v) for v in buckets.values()) or 1

    low_shots: list[int] = []
    per_shot: list[dict] = []
    if shot_durations:
        # 归镜用**秒桶中心**（s+0.5）而不是 int(cursor)：镜头边界落在某一秒中间时，
        # int(cursor) 会把边界那一秒算给下一镜（实测把镜7 的死区均值从 0.93 抬到 1.04，
        # 结果报了镜1 却漏掉真凶镜7）。
        cursor = 0.0
        for idx, dur in enumerate(shot_durations, start=1):
            lo, hi = cursor, cursor + dur
            centers = [(s + 0.5, v) for s, v in per_second.items() if lo <= s + 0.5 < hi]
            mean_v = round(statistics.mean([v for _, v in centers]), 3) if centers else None
            # 判据：**这一镜里有没有一段连续的"几乎不动"**（≥2 秒）。
            # 不用"逐秒均值 < 阈值"：均值会被镜头切换那一秒（帧差天然很大）和慢摇镜稀释，
            # 实测漏掉了真凶（镜7 均值 1.04 却冻了 4 秒）。
            runs_here = [
                r for r in dead_runs
                if any(lo <= s + 0.5 < hi for s in range(r[0], r[1] + 1))
            ]
            per_shot.append({
                "shot": idx, "start": round(lo, 2), "end": round(hi, 2),
                "mean_diff": mean_v,
                "dead_seconds": [s for s in dead if lo <= s + 0.5 < hi],
                "dead_runs": runs_here,
            })
            if runs_here:
                low_shots.append(idx)
            cursor = hi

    return {
        "peak": round(peak, 3),
        "per_second": per_second,
        "dead_seconds": dead,
        "dead_runs": dead_runs,
        "static_frames": static_frames,
        "static_ratio": round(static_frames / total_frames, 4),
        "per_shot": per_shot,
        "low_motion_shots": low_shots,
    }


async def measure_black_bars(video: Path, width: int, height: int) -> dict:
    """cropdetect 出的有效画面 vs 画布 —— 不等就是被加过黑边（画幅被归一）。"""
    # cropdetect 的结果走 **info 级**日志，`-v error` 会把它吞掉 → 这里不能压日志级别，
    # 只能靠 `-nostats` 去掉进度行。写成 `-v error` 会静默返回空 → 黑边永远查不出来。
    txt = await _run([
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(video),
        "-vf", "cropdetect=24:2:0", "-an", "-f", "null", "-",
    ])
    crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", txt)
    if not crops:
        return {"crop": None, "bar_ratio": None}
    cw, ch, cx, cy = (int(x) for x in crops[-1])
    ratio = 1.0 - (cw * ch) / float(max(1, width * height))
    return {"crop": f"{cw}x{ch}+{cx}+{cy}", "bar_ratio": round(ratio, 4)}


async def _caption_png_stats(png: Path) -> dict:
    """一张字幕 PNG 的墨水占比 + 墨在条内的纵向范围。"""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-i", str(png), "-vf", "alphaextract",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    data, _ = await proc.communicate()
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0", str(png),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    dims, _ = await p.communicate()
    if not data or not dims.strip():
        return {"file": png.name, "ink": 0.0, "height": 0, "ink_bottom": None}
    w, h = (int(x) for x in dims.decode().strip().split(","))
    ink = sum(1 for b in data if b > 8) / max(1, len(data))
    rows = [y for y in range(h) if any(data[y * w + x] > 8 for x in range(w))]
    return {
        "file": png.name,
        "ink": round(ink, 5),
        "height": h,
        "ink_bottom": rows[-1] if rows else None,
        "ink_top": rows[0] if rows else None,
    }


async def measure_captions(
    caption_dir: Path,
    *,
    canvas_height: int,
    margin_v: int = DEFAULT_SUBTITLE_MARGIN_V,
) -> dict:
    """字幕条检查：残句（墨水异常少）+ 距画面底的像素距离（平台 UI 遮挡）。

    残句用**相对判据**：跟本集所有字幕的墨水**中位数**比。
    绝对阈值抓不到真实残句 —— 实测正常字幕墨水 0.028–0.073，被裁成「一家。」只剩
    三个字时墨水约 0.005，比任何"看起来很低"的绝对下限（0.0015）都高得多。
    """
    pngs = sorted(caption_dir.glob("*.png")) if caption_dir.is_dir() else []
    if not pngs:
        return {"count": 0}
    rows = [await _caption_png_stats(p) for p in pngs]
    inks = [r["ink"] for r in rows if r["ink"] > 0]
    median_ink = round(statistics.median(inks), 5) if inks else 0.0
    low_thr = max(MIN_CAPTION_INK, median_ink * LOW_CAPTION_INK_RATIO)

    bottoms = []
    for r in rows:
        if r["ink_bottom"] is None:
            continue
        band_top = canvas_height - margin_v - r["height"]
        bottoms.append(canvas_height - (band_top + r["ink_bottom"]))
    return {
        "count": len(rows),
        "min_ink": min(r["ink"] for r in rows),
        "worst_file": min(rows, key=lambda r: r["ink"])["file"],
        "median_ink": median_ink,
        "low_ink_files": [r["file"] for r in rows if r["ink"] <= low_thr],
        "min_bottom_px": min(bottoms) if bottoms else None,
        "rows": rows,
    }


async def inspect_delivery(
    video: Path,
    *,
    expect_size: Optional[tuple[int, int]] = None,
    platform: str = "douyin",
    shot_durations: Optional[list[float]] = None,
    caption_dir: Optional[Path] = None,
    subtitle_margin_v: int = DEFAULT_SUBTITLE_MARGIN_V,
    deep: bool = True,
) -> DeliveryQaReport:
    """跑一遍文件级自检。**永不抛异常** —— 自检失败不该让一集出不了片。"""
    video = Path(video)
    report = DeliveryQaReport(video=str(video), platform=platform)
    issues: list[DeliveryIssue] = []

    # 只挡"文件根本没写出来/半截"（0 字节、占位文件）。别拿 MB 级当阈值 ——
    # 单测里现造的小样本只有几十 KB，会被误判成 missing_video。
    if not video.exists() or video.stat().st_size < 1_000:
        report.issues = [DeliveryIssue("missing_video", "block",
                                       f"成片不存在或过小: {video}")]
        return report

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            report.issues = [DeliveryIssue("no_ffmpeg", "warn", f"缺少 {tool}，无法自检")]
            return report

    info = await _probe(video)
    c = _container_from_probe(info)
    report.container = c

    if expect_size and (c["width"], c["height"]) != tuple(expect_size):
        issues.append(DeliveryIssue(
            "canvas", "block",
            f"画布 {c['width']}x{c['height']}，期望 {expect_size[0]}x{expect_size[1]}",
        ))
    if c["fps"] < 24:
        issues.append(DeliveryIssue("fps", "warn", f"帧率 {c['fps']}fps < 24，会有拖影"))
    if not (5 <= c["duration"] <= 180):
        issues.append(DeliveryIssue("duration", "warn", f"时长 {c['duration']}s 不在 5–180s"))
    if c["vbitrate_kbps"] < MIN_VBITRATE_KBPS_1080:
        issues.append(DeliveryIssue(
            "bitrate", "warn", f"码率 {c['vbitrate_kbps']} kbps < {MIN_VBITRATE_KBPS_1080}"))
    if not await has_audio_stream(video):
        issues.append(DeliveryIssue("no_audio", "block", "成片没有音轨"))
    elif c["channels"] < 2:
        issues.append(DeliveryIssue("mono", "warn",
                                    f"{c['channels']}ch 单声道，手机上发闷"))

    loud = await measure_loudness(video)
    report.loudness = loud
    if loud and loud.get("integrated_lufs") is not None:
        lufs = float(loud["integrated_lufs"])
        if not (LOUDNESS_MIN <= lufs <= LOUDNESS_MAX):
            issues.append(DeliveryIssue(
                "loudness", "block",
                f"{lufs} LUFS 不在 {LOUDNESS_MIN}~{LOUDNESS_MAX}（投放区间）",
            ))

    motion = await measure_motion(video, shot_durations)
    report.motion = motion
    if motion["static_ratio"] is not None and motion["static_ratio"] > MAX_STATIC_RATIO:
        issues.append(DeliveryIssue(
            "static_ratio", "warn",
            f"近静止帧 {motion['static_frames']} = {motion['static_ratio']:.1%} "
            f"> {MAX_STATIC_RATIO:.0%}（观感像图片轮播）",
        ))
    for run in motion["dead_runs"]:
        issues.append(DeliveryIssue(
            "dead_zone", "block",
            f"{run[0]}–{run[1]}s 连续 {run[1] - run[0] + 1} 秒画面几乎不动（死区）",
        ))
    if motion["low_motion_shots"]:
        issues.append(DeliveryIssue(
            "low_motion_shots", "block",
            f"含死区的镜: {motion['low_motion_shots']} "
            f"→ 优先改这几个镜的首帧（首帧里要有可见的运动主体）/ 运动提示词",
        ))

    bars = await measure_black_bars(video, c["width"], c["height"])
    report.bars = bars
    if bars["bar_ratio"] is not None and bars["bar_ratio"] > MAX_BAR_RATIO:
        issues.append(DeliveryIssue(
            "black_bars", "block",
            f"有效画面 {bars['crop']}，黑边占比 {bars['bar_ratio']:.1%}（画幅被归一过）",
        ))

    if deep and caption_dir:
        caps = await measure_captions(
            caption_dir, canvas_height=c["height"], margin_v=subtitle_margin_v)
        report.captions = caps
        if caps.get("count"):
            if caps.get("low_ink_files"):
                issues.append(DeliveryIssue(
                    "caption_ink", "block",
                    f"字幕 {caps['low_ink_files']} 墨水 {caps['min_ink']} 远低于本集中位数 "
                    f"{caps['median_ink']}（疑似被裁成残句）",
                ))
            elif caps["min_ink"] <= MIN_CAPTION_INK:
                issues.append(DeliveryIssue(
                    "caption_ink", "block",
                    f"字幕 {caps['worst_file']} 墨水 {caps['min_ink']} 几乎为 0（被裁没了）",
                ))
            safe = PLATFORM_SAFE_BOTTOM.get(platform, 300)
            if caps.get("min_bottom_px") is not None and caps["min_bottom_px"] < safe:
                issues.append(DeliveryIssue(
                    "caption_safe_area", "warn",
                    f"字幕距画面底 {caps['min_bottom_px']}px < {platform} 安全区 {safe}px"
                    f"（会被底部 UI 遮）",
                ))

    report.issues = issues
    return report
