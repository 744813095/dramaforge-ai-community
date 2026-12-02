"""Persist actionable video failure reasons and paid candidates."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0007_video_failure_transparency"
down_revision = "0006_video_task_restart_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "storyboards",
        sa.Column("video_failure_code", sa.String(length=50), nullable=True),
    )
    op.add_column(
        "storyboards",
        sa.Column("video_failure_message", sa.Text(), nullable=True),
    )
    op.add_column(
        "storyboards",
        sa.Column("video_failure_details", sa.JSON(), nullable=True),
    )
    op.add_column(
        "storyboards",
        sa.Column("video_candidate_url", sa.String(length=500), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("storyboards", "video_candidate_url")
    op.drop_column("storyboards", "video_failure_details")
    op.drop_column("storyboards", "video_failure_message")
    op.drop_column("storyboards", "video_failure_code")
