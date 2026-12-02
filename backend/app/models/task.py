"""异步任务模型"""

from typing import Optional
from datetime import datetime
from sqlalchemy import String, Text, Integer, Float, DateTime, ForeignKey, JSON
from sqlalchemy.orm import Mapped, mapped_column
from ..database import Base


class Task(Base):
    """异步任务"""
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_type: Mapped[str] = mapped_column(String(50), nullable=False)  # text/image/video/tts/compose
    task_name: Mapped[str] = mapped_column(String(200), nullable=False)

    # 关联
    project_id: Mapped[Optional[int]] = mapped_column(Integer)
    episode_id: Mapped[Optional[int]] = mapped_column(Integer)
    storyboard_id: Mapped[Optional[int]] = mapped_column(Integer)

    # 状态
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending/processing/completed/failed
    progress: Mapped[int] = mapped_column(Integer, default=0)           # 0-100
    total_steps: Mapped[int] = mapped_column(Integer, default=0)        # 总步数（用于计算进度百分比）
    error_message: Mapped[Optional[str]] = mapped_column(Text)

    # 结果
    result: Mapped[Optional[dict]] = mapped_column(JSON)

    # character consistency v3 运行时字段（Alembic 0002）
    payload: Mapped[Optional[dict]] = mapped_column(JSON)
    checkpoint: Mapped[Optional[dict]] = mapped_column(JSON)
    capability_profile_version: Mapped[Optional[str]] = mapped_column(String(64))

    # local stable production runtime（Alembic 0004）
    current_stage: Mapped[Optional[str]] = mapped_column(String(40))
    waiting_reason: Mapped[Optional[str]] = mapped_column(String(60))
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    cancel_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    state_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    # 耗时
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AIConfig(Base):
    """AI 服务配置"""
    __tablename__ = "ai_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)  # openai/zhipu/minimax/volcengine/ali

    # 连接配置
    base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    api_key: Mapped[str] = mapped_column(String(500), nullable=False)
    model: Mapped[Optional[str]] = mapped_column(String(100))
    endpoint: Mapped[Optional[str]] = mapped_column(String(500))  # 自定义端点

    # 用途
    service_type: Mapped[str] = mapped_column(String(50))  # text/image/video/tts
    is_default: Mapped[bool] = mapped_column(default=False)
    priority: Mapped[int] = mapped_column(Integer, default=0)

    # 额外参数
    extra_params: Mapped[Optional[dict]] = mapped_column(JSON)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
