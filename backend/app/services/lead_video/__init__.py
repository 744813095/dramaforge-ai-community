"""单条引流视频模块（lead_video）。

与 `services/comic` 的区别：comic 面向**多集连载漫剧**（12-18 镜/集、混合 i2v + zoompan、
矩阵号批量），lead_video 面向**单条成片引流**（3-8 镜、**全 i2v**、影视化后处理、
一条 20-40s 垂直短视频，用来投流/涨粉）。

推荐流水线顺序：
    compose（拼接） → film_grade（影视化） → burn_captions（字幕）
字幕必须在 film_grade 之后，否则颗粒会盖在字幕上。

本包分两层：

**纯函数层**（无 DB 依赖，`uv run pytest` 可直接跑）——
- `film_grade` —— 「逼近电视剧画质」的后处理链
  （24fps / 调色 / 胶片颗粒 / 暗角 / 锐化 / CRF18 + tune film + 码率上限）
- `subtitles_overlay` —— 字幕烧录（Chrome 渲透明 PNG + ffmpeg overlay），
  **绕开本机 ffmpeg 缺 libass 的问题**（subtitles/ass/drawtext 全部缺失）
- `prompt` —— 引流提示词编译 + 三条硬约束校验
  （元素密度留白 / 一镜一微动作 / 影视化词统一）

**编排层**（依赖 sqlalchemy / AIManager，需用**系统 python3** 跑）——
- `pipeline` —— 题材+钩子 → LLM 分镜（带 provider 降级链）→ 全 i2v → 拼接
  → 影视化 → 字幕。**不写数据库**，产物落 `storage/lead/<run_id>/`。

pipeline 故意不在这里 import：它依赖 sqlalchemy，拉进来会让纯函数层在轻量
环境（`uv run pytest`）不可用。要用就显式
`from app.services.lead_video import pipeline`。
"""

from .film_grade import (
    CINEMA_FPS,
    DEFAULT_FILM_PRESET,
    DELIVERY_SIZE,
    FILM_BUFSIZE,
    FILM_CRF,
    FILM_MAXRATE,
    FILM_PRESETS,
    FILM_TUNE,
    FilmGradeError,
    FilmPreset,
    apply_film_grade,
    build_film_filter,
    list_presets,
    resolve_preset,
)
from .prompt import (
    ASPECT_LABEL,
    CINEMA_LOOK,
    LEAD_NEGATIVE_PROMPT,
    LEAD_PROMPT_V1,
    NEGATIVE_SPACE_CLAUSE,
    LeadPromptError,
    LeadShot,
    LeadVideoBrief,
    build_first_frame_prompt,
    build_i2v_prompt,
    build_negative_prompt,
    check_action,
    normalize_action,
    summarize,
    validate_brief,
)
from .subtitles_overlay import (
    CAPTION_BAND_HEIGHT,
    CAPTION_STYLES,
    DEFAULT_CAPTION_STYLE,
    Caption,
    CaptionError,
    CaptionStyle,
    burn_captions,
    build_caption_html,
    build_overlay_complex,
    captions_from_shots,
    list_caption_styles,
    render_caption_png,
    resolve_caption_style,
    validate_captions,
)

__all__ = [
    # film_grade
    "CINEMA_FPS",
    "DEFAULT_FILM_PRESET",
    "DELIVERY_SIZE",
    "FILM_BUFSIZE",
    "FILM_CRF",
    "FILM_MAXRATE",
    "FILM_PRESETS",
    "FILM_TUNE",
    "FilmGradeError",
    "FilmPreset",
    "apply_film_grade",
    "build_film_filter",
    "list_presets",
    "resolve_preset",
    # subtitles_overlay
    "CAPTION_BAND_HEIGHT",
    "CAPTION_STYLES",
    "DEFAULT_CAPTION_STYLE",
    "Caption",
    "CaptionError",
    "CaptionStyle",
    "burn_captions",
    "build_caption_html",
    "build_overlay_complex",
    "captions_from_shots",
    "list_caption_styles",
    "render_caption_png",
    "resolve_caption_style",
    "validate_captions",
    # prompt
    "ASPECT_LABEL",
    "CINEMA_LOOK",
    "LEAD_NEGATIVE_PROMPT",
    "LEAD_PROMPT_V1",
    "NEGATIVE_SPACE_CLAUSE",
    "LeadPromptError",
    "LeadShot",
    "LeadVideoBrief",
    "build_first_frame_prompt",
    "build_i2v_prompt",
    "build_negative_prompt",
    "check_action",
    "normalize_action",
    "summarize",
    "validate_brief",
]
