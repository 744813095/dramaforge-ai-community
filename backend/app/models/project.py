"""项目模型"""

from typing import Optional
from datetime import datetime
from sqlalchemy import String, Text, Integer, DateTime, ForeignKey, JSON, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from ..database import Base


class Project(Base):
    """短剧项目"""
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)

    # 创作配置（来自 short-drama 方法论）
    genre: Mapped[Optional[str]] = mapped_column(String(100))        # 题材（可组合，如"战神+萌宝"）
    audience: Mapped[Optional[str]] = mapped_column(String(50))      # 男频/女频/全年龄
    tone: Mapped[Optional[str]] = mapped_column(String(50))          # 爽燃/甜虐/搞笑/暗黑/温情
    ending_type: Mapped[Optional[str]] = mapped_column(String(50))   # 大团圆/开放式/反转式/悲剧
    total_episodes: Mapped[int] = mapped_column(Integer, default=60)
    language: Mapped[str] = mapped_column(String(10), default="zh-CN")  # zh-CN / en
    # 制作模式：video=短剧（默认，向后兼容） | comic=漫剧（动态漫）
    production_mode: Mapped[str] = mapped_column(String(10), default="video")

    # 状态
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft/planning/writing/recording/exporting/done

    # 故事骨架（JSON，存储三幕结构、节奏曲线、付费卡点等）
    story_structure: Mapped[Optional[dict]] = mapped_column(JSON)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关系
    characters: Mapped[list["Character"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    scenes: Mapped[list["Scene"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    episodes: Mapped[list["Episode"]] = relationship(back_populates="project", cascade="all, delete-orphan")


class Episode(Base):
    """分集"""
    __tablename__ = "episodes"
    __table_args__ = (UniqueConstraint("project_id", "episode_number", name="uq_episode_project_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False)
    episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[Optional[str]] = mapped_column(String(200))

    # 剧本内容
    outline: Mapped[Optional[str]] = mapped_column(Text)          # 分集大纲
    script_content: Mapped[Optional[str]] = mapped_column(Text)   # 完整剧本
    summary: Mapped[Optional[str]] = mapped_column(Text)          # 结构化摘要（用于跨集连贯性）

    # 质量评分
    quality_score: Mapped[Optional[dict]] = mapped_column(JSON)   # {rhythm: 8, satisfaction: 7, ...}
    review_notes: Mapped[Optional[str]] = mapped_column(Text)     # 审核意见

    # 状态
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft/outlined/written/reviewed/approved

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    project: Mapped["Project"] = relationship(back_populates="episodes")
    storyboards: Mapped[list["Storyboard"]] = relationship(back_populates="episode", cascade="all, delete-orphan")
