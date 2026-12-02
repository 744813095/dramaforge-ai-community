"""成片音画统一常量（短剧 + 漫剧）。"""

TARGET_LUFS = -16.0
TARGET_TP = -1.5
# Preview mixers historically use an 8 LU loudness range.  Final publish
# output has its own stricter EBU window and is exposed separately below.
TARGET_LRA = 8.0
PUBLISH_TARGET_LRA = 11.0
BGM_SINE_HZ = 220
BGM_VOLUME = 0.018
LOUDNORM_CHAIN = (
    f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA={TARGET_LRA},"
    "acompressor=threshold=-18dB:ratio=2.4:attack=10:release=110"
)

HEAD_PAD = 0.12
TAIL_PAD = 0.28
MIN_VISUAL_DUR = 1.5

DEFAULT_SUBTITLE_MARGIN_V = 72
LUFS_TOLERANCE = 1.5

# ── 视频编码质量 ──
# 省略 -crf/-preset 时 libx264 等价 CRF≈23（明显过压）；显式 CRF 18 + slow 近视觉无损，
# 用来抵消 render → mux → concat 全链路多次重编码累积的代际损失。整条链路统一用这组参数。
X264_CRF = "18"
X264_PRESET = "slow"
VIDEO_ENCODE_ARGS: list[str] = [
    "-c:v", "libx264", "-preset", X264_PRESET, "-crf", X264_CRF, "-pix_fmt", "yuv420p",
]
# 对白音轨编码参数（成片主音频）。
AUDIO_ENCODE_ARGS: list[str] = ["-c:a", "aac", "-b:a", "192k"]

# ── 分辨率（源头画质）──
# 成片为 1080×1920；出图用 64 像素倍数且宽 ≥1080，让本地渲染阶段是"缩小"而非"放大"，
# 从源头避免低分辨率放大导致的糊。出图 768×1344 曾被放大到 1080 宽，先天损失清晰度。
COMIC_IMAGE_SIZE = "1088x1920"          # 文生图/立绘画布（64 倍数、宽≥1080）
COMIC_LOCAL_CLIP_SIZE: tuple[int, int] = (1080, 1920)  # zoompan/视差本地渲染目标尺寸
