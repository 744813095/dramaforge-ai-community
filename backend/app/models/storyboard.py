"""分镜模型"""

from typing import Optional
from datetime import datetime
from sqlalchemy import String, Text, Integer, Float, DateTime, ForeignKey, JSON, Table, Column
from sqlalchemy.orm import Mapped, mapped_column, relationship
from ..database import Base


# 分镜-角色关联表（多对多）
storyboard_characters = Table(
    "storyboard_characters",
    Base.metadata,
    Column("storyboard_id", Integer, ForeignKey("storyboards.id"), primary_key=True),
    Column("character_id", Integer, ForeignKey("characters.id"), primary_key=True),
)


class Storyboard(Base):
    """分镜"""
    __tablename__ = "storyboards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    episode_id: Mapped[int] = mapped_column(Integer, ForeignKey("episodes.id"), nullable=False)
    scene_id: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("scenes.id"))
    shot_number: Mapped[int] = mapped_column(Integer, nullable=False)

    # 分镜内容
    title: Mapped[Optional[str]] = mapped_column(String(200))
    shot_type: Mapped[Optional[str]] = mapped_column(String(50))     # 远景/全景/中景/近景/特写
    angle: Mapped[Optional[str]] = mapped_column(String(50))         # 平视/仰视/俯视
    movement: Mapped[Optional[str]] = mapped_column(String(50))      # 固定/推/拉/摇/移/跟
    action: Mapped[Optional[str]] = mapped_column(Text)              # 角色动作
    dialogue: Mapped[Optional[str]] = mapped_column(Text)            # 台词
    description: Mapped[Optional[str]] = mapped_column(Text)         # 画面描述
    duration: Mapped[float] = mapped_column(Float, default=3.0)   # 秒

    # AI 提示词
    image_prompt: Mapped[Optional[str]] = mapped_column(Text)        # 图片生成提示词
    video_prompt: Mapped[Optional[str]] = mapped_column(Text)        # 视频生成提示词
    bgm_prompt: Mapped[Optional[str]] = mapped_column(String(200))   # BGM 描述
    sound_effect: Mapped[Optional[str]] = mapped_column(String(200)) # 音效描述

    # 生成资源
    first_frame_image: Mapped[Optional[str]] = mapped_column(String(500))
    last_frame_image: Mapped[Optional[str]] = mapped_column(String(500))
    video_url: Mapped[Optional[str]] = mapped_column(String(500))
    tts_audio_url: Mapped[Optional[str]] = mapped_column(String(500))
    subtitle_url: Mapped[Optional[str]] = mapped_column(String(500))
    composed_video_url: Mapped[Optional[str]] = mapped_column(String(500))
    # 当前视频 provider task 的精确所有权；run_id 为空表示 standalone 请求。
    current_video_task_id: Mapped[Optional[str]] = mapped_column(String(200))
    current_video_run_id: Mapped[Optional[str]] = mapped_column(String(36))
    current_video_config_id: Mapped[Optional[int]] = mapped_column(Integer)
    current_video_provider: Mapped[Optional[str]] = mapped_column(String(50))
    current_video_model: Mapped[Optional[str]] = mapped_column(String(100))
    # 持久化视频终态原因；候选视频独立于正式 video_url，供人工审核采用。
    video_failure_code: Mapped[Optional[str]] = mapped_column(String(50))
    video_failure_message: Mapped[Optional[str]] = mapped_column(Text)
    video_failure_details: Mapped[Optional[dict]] = mapped_column(JSON)
    video_candidate_url: Mapped[Optional[str]] = mapped_column(String(500))
    # 漫剧运镜参数：{type:push|pull|pan|track|static, ...}
    motion: Mapped[Optional[dict]] = mapped_column(JSON)
    # 漫剧多图层视差预留（V2 用），V1 恒为 None
    layers: Mapped[Optional[list]] = mapped_column(JSON)

    # 状态：pending → prepped → image_ready → video_ready → audio_ready → composed → done
    status: Mapped[str] = mapped_column(String(20), default="pending")

    # character-consistency P0-C canonical media contract (Alembic 0003).
    # media_generation_token: bumped atomically by unlock/force/invalidate; the
    # snapshot/finalize CAS gate. Pointer columns reference
    # asset_provenance.artifact_id (stable id); legacy URL columns above are only
    # mirrors of the current artifact.
    media_generation_token: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_frame_artifact_id: Mapped[Optional[str]] = mapped_column(String(36))
    video_artifact_id: Mapped[Optional[str]] = mapped_column(String(36))
    composed_artifact_id: Mapped[Optional[str]] = mapped_column(String(36))
    qc_status: Mapped[str] = mapped_column(String(30), nullable=False, default="qc_pending")
    qc_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    qc_detail: Mapped[Optional[dict]] = mapped_column(JSON)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    episode: Mapped["Episode"] = relationship(back_populates="storyboards")
    characters: Mapped[list["Character"]] = relationship(secondary=storyboard_characters)
