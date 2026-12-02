"""角色和场景模型"""

from typing import Optional
from datetime import datetime
from sqlalchemy import String, Text, Integer, Float, DateTime, ForeignKey, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from ..database import Base


class Character(Base):
    """角色"""
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)

    # 角色定位
    role_type: Mapped[Optional[str]] = mapped_column(String(50))   # protagonist/antagonist/supporting/minor
    role_description: Mapped[Optional[str]] = mapped_column(Text)  # 公开身份 vs 真实身份

    # 角色设定
    age: Mapped[Optional[str]] = mapped_column(String(50))
    appearance: Mapped[Optional[str]] = mapped_column(Text)       # 外貌描述
    personality: Mapped[Optional[str]] = mapped_column(Text)      # 性格关键词
    motivation: Mapped[Optional[str]] = mapped_column(Text)       # 核心动机
    conflict: Mapped[Optional[str]] = mapped_column(Text)         # 最大冲突点
    satisfaction_role: Mapped[Optional[str]] = mapped_column(Text) # 爽点功能
    catchphrase: Mapped[Optional[str]] = mapped_column(String(200)) # 口头禅

    # AI 生成相关
    image_prompt: Mapped[Optional[str]] = mapped_column(Text)     # 形象生成提示词
    image_url: Mapped[Optional[str]] = mapped_column(String(500)) # 角色图片
    reference_images: Mapped[Optional[dict]] = mapped_column(JSON) # 参考图列表

    # 定妆（character consistency v3；由 Alembic 0002 落库）
    costume: Mapped[Optional[str]] = mapped_column(Text)
    hairstyle: Mapped[Optional[str]] = mapped_column(Text)
    accessories: Mapped[Optional[str]] = mapped_column(Text)
    sheet_phase: Mapped[str] = mapped_column(String(20), default="none", server_default="none")
    sheet_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sheet_row_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    face_anchor_status: Mapped[str] = mapped_column(String(20), default="none", server_default="none")
    sheet_locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # 配音
    voice_style: Mapped[Optional[str]] = mapped_column(String(100)) # 音色描述
    voice_provider: Mapped[Optional[str]] = mapped_column(String(50))
    voice_id: Mapped[Optional[str]] = mapped_column(String(100))

    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    project: Mapped["Project"] = relationship(back_populates="characters")


class Scene(Base):
    """场景"""
    __tablename__ = "scenes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(Integer, ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)

    location: Mapped[Optional[str]] = mapped_column(String(200))   # 地点
    time_of_day: Mapped[Optional[str]] = mapped_column(String(50)) # 时间：日/夜/黄昏
    description: Mapped[Optional[str]] = mapped_column(Text)       # 场景描述
    atmosphere: Mapped[Optional[str]] = mapped_column(Text)        # 氛围

    # AI 生成
    image_prompt: Mapped[Optional[str]] = mapped_column(Text)
    image_url: Mapped[Optional[str]] = mapped_column(String(500))

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    project: Mapped["Project"] = relationship(back_populates="scenes")
