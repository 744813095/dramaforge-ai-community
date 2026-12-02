"""Persist exact provider ownership for recoverable video tasks."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_video_task_restart_recovery"
down_revision = "0005_repair_media_artifact_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "storyboards",
        sa.Column("current_video_config_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "storyboards",
        sa.Column("current_video_provider", sa.String(length=50), nullable=True),
    )
    op.add_column(
        "storyboards",
        sa.Column("current_video_model", sa.String(length=100), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("storyboards", "current_video_model")
    op.drop_column("storyboards", "current_video_provider")
    op.drop_column("storyboards", "current_video_config_id")
