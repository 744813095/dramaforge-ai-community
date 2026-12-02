"""向后兼容：请使用 app.services.media.subtitles。"""

from ..media.subtitles import (
    caption_for_subtitle,
    srt_timestamp,
    strip_dialogue_noise,
    write_episode_srt,
)

__all__ = [
    "strip_dialogue_noise",
    "caption_for_subtitle",
    "srt_timestamp",
    "write_episode_srt",
]