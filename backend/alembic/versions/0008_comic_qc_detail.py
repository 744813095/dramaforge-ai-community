"""Storyboard delivery-gate detail for comic repair."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0008_comic_qc_detail"
down_revision = "0007_video_failure_transparency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("storyboards", sa.Column("qc_detail", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("storyboards", "qc_detail")
