"""Repair media-contract indexes that may be absent on stamped 0004 databases.

Some local databases were marked as ``0004_local_stable_production`` after
being created through the legacy ``create_all`` bootstrap path.  The tables
exist in those databases, but the indexes introduced by Alembic 0003 may not.
In particular, SQLite requires the parent key of
``media_artifact_refs.artifact_id`` to be UNIQUE; without
``uq_asset_provenance_artifact_id`` every ref insert fails with
``foreign key mismatch``.

All statements are idempotent so correctly migrated databases are unchanged.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_repair_media_artifact_indexes"
down_revision = "0004_local_stable_production"
branch_labels = None
depends_on = None


class DuplicateArtifactId(RuntimeError):
    code = "DUPLICATE_ARTIFACT_ID"


def _audit_duplicate_artifact_ids(bind) -> None:
    rows = bind.execute(
        sa.text(
            "SELECT artifact_id, COUNT(*) AS count "
            "FROM asset_provenance GROUP BY artifact_id HAVING count > 1"
        )
    ).fetchall()
    if rows:
        duplicates = ", ".join(f"{row[0]}({row[1]})" for row in rows)
        raise DuplicateArtifactId(
            "asset_provenance has duplicate artifact_id values; "
            f"refusing index repair: {duplicates}"
        )


def upgrade() -> None:
    bind = op.get_bind()
    _audit_duplicate_artifact_ids(bind)

    statements = (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_provenance_artifact_id "
        "ON asset_provenance (artifact_id)",
        "CREATE INDEX IF NOT EXISTS ix_asset_provenance_storyboard_kind "
        "ON asset_provenance (storyboard_id, kind, is_current, is_stale)",
        "CREATE INDEX IF NOT EXISTS ix_asset_provenance_episode_kind "
        "ON asset_provenance (episode_id, kind, is_current, is_stale)",
        "CREATE INDEX IF NOT EXISTS ix_asset_provenance_task "
        "ON asset_provenance (task_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_current_storyboard_kind "
        "ON asset_provenance (storyboard_id, kind) "
        "WHERE is_current = 1 AND storyboard_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_current_episode_kind "
        "ON asset_provenance (episode_id, kind) "
        "WHERE is_current = 1 AND episode_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_current_project_kind "
        "ON asset_provenance (project_id, kind) "
        "WHERE is_current = 1 AND project_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS ix_media_refs_character_revision "
        "ON media_artifact_refs (character_id, ref_sheet_revision)",
        "CREATE INDEX IF NOT EXISTS ix_media_refs_artifact "
        "ON media_artifact_refs (artifact_id)",
        "CREATE INDEX IF NOT EXISTS ix_media_refs_source_artifact "
        "ON media_artifact_refs (source_artifact_id)",
    )
    for statement in statements:
        op.execute(sa.text(statement))


def downgrade() -> None:
    # These indexes belong to the 0003 contract. Downgrading only this repair
    # revision must not recreate the broken, FK-invalid 0004 state.
    pass
