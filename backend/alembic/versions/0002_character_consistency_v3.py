"""Character consistency v3 schema (P0-A).

Extends ``characters`` and ``tasks`` and introduces the four new first-class
entities required by the character-consistency architecture:

* ``character_views``          - per-view sheet candidates/accepted/history
* ``character_face_embeddings`` - revision-bound face anchors (float32 LE BLOB)
* ``task_leases``              - atomic operation occupancy + fencing tokens
* ``asset_provenance``         - immutable media provenance + current pointer

Only the schema is created here; behavioural guards live in
``app.services.character_guard`` and the state machines belong to P0-B/C.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_character_consistency_v3"
down_revision = "0001_existing_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- characters: sheet columns -------------------------------------
    with op.batch_alter_table("characters") as batch:
        batch.add_column(sa.Column("costume", sa.Text()))
        batch.add_column(sa.Column("hairstyle", sa.Text()))
        batch.add_column(sa.Column("accessories", sa.Text()))
        batch.add_column(sa.Column("sheet_phase", sa.String(20), nullable=False, server_default="none"))
        batch.add_column(sa.Column("sheet_revision", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("sheet_row_version", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("face_anchor_status", sa.String(20), nullable=False, server_default="none"))
        batch.add_column(sa.Column("sheet_locked_at", sa.DateTime()))

    op.create_index(
        "ix_characters_project_sheet",
        "characters",
        ["project_id", "sheet_phase", "sort_order"],
    )
    op.create_index(
        "uq_characters_project_name",
        "characters",
        ["project_id", "name"],
        unique=True,
    )

    # --- tasks: runner/fencing columns ---------------------------------
    with op.batch_alter_table("tasks") as batch:
        batch.add_column(sa.Column("payload", sa.JSON()))
        batch.add_column(sa.Column("checkpoint", sa.JSON()))
        batch.add_column(sa.Column("capability_profile_version", sa.String(64)))

    # --- character_views -----------------------------------------------
    op.create_table(
        "character_views",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("character_id", sa.Integer(), sa.ForeignKey("characters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sheet_revision", sa.Integer(), nullable=False),
        sa.Column("view_type", sa.String(20), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(20), nullable=False, server_default="candidate"),
        sa.Column("based_on_view_id", sa.String(36), sa.ForeignKey("character_views.id")),
        sa.Column("artifact_id", sa.String(36)),
        sa.Column("url", sa.String(1000)),
        sa.Column("thumbnail_url", sa.String(1000)),
        sa.Column("asset_sha256", sa.String(64)),
        sa.Column("face_presence_status", sa.String(20), nullable=False, server_default="unchecked"),
        sa.Column("row_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("task_id", sa.Integer()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime()),
        sa.UniqueConstraint(
            "character_id", "sheet_revision", "view_type", "attempt",
            name="uq_view_character_revision_type_attempt",
        ),
    )
    op.create_index(
        "ix_sheet_views_character_revision_type",
        "character_views",
        ["character_id", "sheet_revision", "view_type", "attempt"],
    )
    # At most one accepted / one active candidate per (character, revision, view_type).
    op.create_index(
        "uq_view_current_accepted",
        "character_views",
        ["character_id", "sheet_revision", "view_type"],
        unique=True,
        sqlite_where=sa.text("state = 'accepted'"),
    )
    op.create_index(
        "uq_view_active_candidate",
        "character_views",
        ["character_id", "sheet_revision", "view_type"],
        unique=True,
        sqlite_where=sa.text("state = 'candidate'"),
    )

    # --- character_face_embeddings -------------------------------------
    op.create_table(
        "character_face_embeddings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("character_id", sa.Integer(), sa.ForeignKey("characters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sheet_revision", sa.Integer(), nullable=False),
        sa.Column("source_view_id", sa.String(36), sa.ForeignKey("character_views.id")),
        sa.Column("source_asset_sha256", sa.String(64)),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("endian", sa.String(8), nullable=False, server_default="little"),
        sa.Column("embedding", sa.LargeBinary()),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("quality", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "character_id", "sheet_revision", "source_view_id", "source_asset_sha256", "model",
            name="uq_embedding_revision_source_model",
        ),
    )
    op.create_index(
        "ix_embeddings_character_revision_model",
        "character_face_embeddings",
        ["character_id", "sheet_revision", "model", "status"],
    )

    # --- task_leases ---------------------------------------------------
    op.create_table(
        "task_leases",
        sa.Column("operation_key", sa.String(200), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id")),
        sa.Column("resource_type", sa.String(40), nullable=False),
        sa.Column("resource_id", sa.String(64), nullable=False),
        sa.Column("sheet_revision", sa.Integer()),
        sa.Column("operation", sa.String(80), nullable=False),
        sa.Column("worker_id", sa.String(64)),
        sa.Column("lease_token", sa.String(64)),
        sa.Column("lease_epoch", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_until", sa.DateTime()),
        sa.Column("status", sa.String(20), nullable=False, server_default="leased"),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("provider_request_id", sa.String(120)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_task_leases_expiry", "task_leases", ["status", "lease_until"])

    # --- asset_provenance ----------------------------------------------
    op.create_table(
        "asset_provenance",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("artifact_id", sa.String(36), nullable=False),
        sa.Column("project_id", sa.Integer()),
        sa.Column("episode_id", sa.Integer()),
        sa.Column("storyboard_id", sa.Integer()),
        sa.Column("character_id", sa.Integer()),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("url", sa.String(1000)),
        sa.Column("generator", sa.String(120), nullable=False),
        sa.Column("capability_profile_version", sa.String(64)),
        sa.Column("generation_token", sa.Integer()),
        sa.Column("task_id", sa.Integer()),
        sa.Column("ref_sheet_revision", sa.Integer()),
        sa.Column("ref_sheet_view_id", sa.String(36)),
        sa.Column("ref_upload_id", sa.String(36)),
        sa.Column("ref_asset_sha256", sa.String(64)),
        sa.Column("ref_kind", sa.String(20)),
        sa.Column("asset_sha256", sa.String(64)),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("is_stale", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("stale_reason", sa.String(300)),
        sa.Column("generated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "((project_id IS NOT NULL) + (episode_id IS NOT NULL) + "
            "(storyboard_id IS NOT NULL) + (character_id IS NOT NULL)) = 1",
            name="ck_asset_provenance_single_owner",
        ),
    )
    op.create_index(
        "ix_artifact_refs_character_revision",
        "asset_provenance",
        ["character_id", "ref_sheet_revision"],
    )
    # At most one current artifact per character owner + kind.
    op.create_index(
        "uq_asset_current_character_kind",
        "asset_provenance",
        ["character_id", "kind"],
        unique=True,
        sqlite_where=sa.text("is_current = 1 AND character_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_asset_current_character_kind", table_name="asset_provenance")
    op.drop_index("ix_artifact_refs_character_revision", table_name="asset_provenance")
    op.drop_table("asset_provenance")

    op.drop_index("ix_task_leases_expiry", table_name="task_leases")
    op.drop_table("task_leases")

    op.drop_index("ix_embeddings_character_revision_model", table_name="character_face_embeddings")
    op.drop_table("character_face_embeddings")

    op.drop_index("uq_view_active_candidate", table_name="character_views")
    op.drop_index("uq_view_current_accepted", table_name="character_views")
    op.drop_index("ix_sheet_views_character_revision_type", table_name="character_views")
    op.drop_table("character_views")

    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("capability_profile_version")
        batch.drop_column("checkpoint")
        batch.drop_column("payload")

    op.drop_index("uq_characters_project_name", table_name="characters")
    op.drop_index("ix_characters_project_sheet", table_name="characters")
    with op.batch_alter_table("characters") as batch:
        batch.drop_column("sheet_locked_at")
        batch.drop_column("face_anchor_status")
        batch.drop_column("sheet_row_version")
        batch.drop_column("sheet_revision")
        batch.drop_column("sheet_phase")
        batch.drop_column("accessories")
        batch.drop_column("hairstyle")
        batch.drop_column("costume")
