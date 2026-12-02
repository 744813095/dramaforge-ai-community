"""视频管线服务层。

提供统一视频生成、批量处理、成片合成、质量管控等能力，替代原
video.py 单体路由中的内联逻辑。

设计原则：
- 每个服务是独立的 async 函数，便于单元测试
- 错误通过异常传递，调用方决定重试策略
- 进度回调通过 on_progress 参数注入，不耦合数据库写操作
"""
from __future__ import annotations

from .providers import UnifiedVideoProvider
from .composer import ComposeEpisodeOptions, compose_episode, format_episode_video
from .quality import VideoQualityReport, evaluate_clip_quality

__all__ = [
    "UnifiedVideoProvider",
    "ComposeEpisodeOptions",
    "compose_episode",
    "format_episode_video",
    "VideoQualityReport",
    "evaluate_clip_quality",
]
