"""系列圣经与场景卡（短剧 + 漫剧共用）。"""

from .series import (
    build_series_bible,
    bible_prompt_block,
    get_series_bible,
    merge_bible_from_characters,
    save_series_bible,
)
from .scenes import load_scene_cards, resolve_scene_card, scene_prompt_from_card

__all__ = [
    "build_series_bible",
    "bible_prompt_block",
    "get_series_bible",
    "merge_bible_from_characters",
    "save_series_bible",
    "load_scene_cards",
    "resolve_scene_card",
    "scene_prompt_from_card",
]