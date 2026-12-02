"""Local stable production runtime schema (P0–P1).

Additive-only migration on top of ``0003_character_consistency_p0c``:

* ``tasks``                   - runtime stage/wait/CAS/cancel fields
* ``comic_production_runs``   - parent task_id + state_version + updated_at
* ``generation_attempts``     - reconciliation polling timestamps
* ``task_events``             - append-only scrubbed event log

Does not modify or rebuild P0-C tables beyond the four reconciliation columns.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_local_stable_production"
down_revision = "0003_character_consistency_p0c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plain ADD COLUMN keeps existing P0-C indexes/rows intact on SQLite.
    op.add_column("tasks", sa.Column("current_stage", sa.String(40)))
    op.add_column("tasks", sa.Column("waiting_reason", sa.String(60)))
    op.add_column("tasks", sa.Column("next_run_at", sa.DateTime()))
    op.add_column("tasks", sa.Column("cancel_requested_at", sa.DateTime()))
    op.add_column(
        "tasks",
        sa.Column("state_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("tasks", sa.Column("updated_at", sa.DateTime()))
    op.create_index(
        "ix_tasks_status_next_run_at",
        "tasks",
        ["status", "next_run_at"],
    )

    op.add_column(
        "comic_production_runs",
        sa.Column("task_id", sa.Integer()),
    )
    op.add_column(
        "comic_production_runs",
        sa.Column("state_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("comic_production_runs", sa.Column("updated_at", sa.DateTime()))
    op.create_index(
        "ix_comic_runs_task_id_status",
        "comic_production_runs",
        ["task_id", "status"],
    )

    op.add_column("generation_attempts", sa.Column("next_poll_at", sa.DateTime()))
    op.add_column("generation_attempts", sa.Column("last_polled_at", sa.DateTime()))
    op.add_column(
        "generation_attempts", sa.Column("reconcile_reason", sa.String(120))
    )
    op.add_column(
        "generation_attempts", sa.Column("retry_after_seconds", sa.Integer())
    )

    op.create_table(
        "task_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id"), nullable=False),
        sa.Column("run_id", sa.String(36)),
        sa.Column("event_type", sa.String(60), nullable=False),
        sa.Column("level", sa.String(20), nullable=False, server_default="info"),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("stage", sa.String(40)),
        sa.Column("shot_number", sa.Integer()),
        sa.Column("context", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_task_events_task_id_id",
        "task_events",
        ["task_id", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_task_events_task_id_id", table_name="task_events")
    op.drop_table("task_events")

    op.drop_column("generation_attempts", "retry_after_seconds")
    op.drop_column("generation_attempts", "reconcile_reason")
    op.drop_column("generation_attempts", "last_polled_at")
    op.drop_column("generation_attempts", "next_poll_at")

    op.drop_index("ix_comic_runs_task_id_status", table_name="comic_production_runs")
    op.drop_column("comic_production_runs", "updated_at")
    op.drop_column("comic_production_runs", "state_version")
    op.drop_column("comic_production_runs", "task_id")

    op.drop_index("ix_tasks_status_next_run_at", table_name="tasks")
    op.drop_column("tasks", "updated_at")
    op.drop_column("tasks", "state_version")
    op.drop_column("tasks", "cancel_requested_at")
    op.drop_column("tasks", "next_run_at")
    op.drop_column("tasks", "waiting_reason")
    op.drop_column("tasks", "current_stage")
