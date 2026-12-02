"""Character consistency P0-C media contract schema.

Additive-only migration on top of ``0002_character_consistency_v3``:

* ``storyboards``                    - media generation token, three canonical
                                       artifact pointers (FK -> asset_provenance
                                       .artifact_id), QC status/attempts.
* ``asset_provenance``               - ``metadata`` JSON column + a UNIQUE index
                                       on ``artifact_id`` so pointers/refs can FK
                                       to a stable id, plus owner+kind current
                                       partial-unique indexes and lookup indexes.
* ``provider_capability_profiles``   - verified X/Y/Z + combined-mode contract,
                                       one verified row per typed tuple.
* ``generation_attempts``            - per-operation attempt / idempotency ledger.
* ``media_artifact_refs``            - per-ref (kept/dropped) rows for an artifact.

Only the schema is created here; the finalize CAS / TOCTOU behaviour lives in
``app.services.media_artifact`` and ``app.services.shot_first_frame``.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_character_consistency_p0c"
down_revision = "0002_character_consistency_v3"
branch_labels = None
depends_on = None


class DuplicateArtifactId(RuntimeError):
    """Raised when asset_provenance already has duplicate artifact_id values.

    Per spec §6.5 the migration audits duplicates and refuses to upgrade rather
    than guessing a merge; operators must dedupe manually first.
    """

    code = "DUPLICATE_ARTIFACT_ID"


def _audit_duplicate_artifact_ids(bind) -> None:
    rows = bind.execute(
        sa.text(
            "SELECT artifact_id, COUNT(*) c FROM asset_provenance "
            "GROUP BY artifact_id HAVING c > 1"
        )
    ).fetchall()
    if rows:
        dupes = ", ".join(f"{r[0]}({r[1]})" for r in rows)
        raise DuplicateArtifactId(
            f"asset_provenance has duplicate artifact_id values, refusing upgrade: {dupes}"
        )


def upgrade() -> None:
    bind = op.get_bind()

    # --- asset_provenance: audit + metadata + unique(artifact_id) + indexes ---
    _audit_duplicate_artifact_ids(bind)

    # Plain ADD COLUMN (SQLite supports it) — avoid batch recreate so the P0-A
    # partial-unique current index is preserved untouched.
    op.add_column("asset_provenance", sa.Column("metadata", sa.JSON()))

    # A UNIQUE index (not table constraint) is enough for SQLite FKs to target
    # ``artifact_id`` and avoids recreating the table with its partial indexes.
    op.create_index(
        "uq_asset_provenance_artifact_id",
        "asset_provenance",
        ["artifact_id"],
        unique=True,
    )
    op.create_index(
        "ix_asset_provenance_storyboard_kind",
        "asset_provenance",
        ["storyboard_id", "kind", "is_current", "is_stale"],
    )
    op.create_index(
        "ix_asset_provenance_episode_kind",
        "asset_provenance",
        ["episode_id", "kind", "is_current", "is_stale"],
    )
    op.create_index(
        "ix_asset_provenance_task",
        "asset_provenance",
        ["task_id"],
    )
    # One current artifact per non-character owner + kind.
    op.create_index(
        "uq_asset_current_storyboard_kind",
        "asset_provenance",
        ["storyboard_id", "kind"],
        unique=True,
        sqlite_where=sa.text("is_current = 1 AND storyboard_id IS NOT NULL"),
    )
    op.create_index(
        "uq_asset_current_episode_kind",
        "asset_provenance",
        ["episode_id", "kind"],
        unique=True,
        sqlite_where=sa.text("is_current = 1 AND episode_id IS NOT NULL"),
    )
    op.create_index(
        "uq_asset_current_project_kind",
        "asset_provenance",
        ["project_id", "kind"],
        unique=True,
        sqlite_where=sa.text("is_current = 1 AND project_id IS NOT NULL"),
    )

    # --- storyboards: token + pointers + QC --------------------------------
    # Plain ADD COLUMN to avoid a batch recreate (storyboards carries unnamed
    # legacy FKs to episodes/scenes that batch mode cannot reflect). Pointer
    # columns reference asset_provenance.artifact_id at the ORM/service layer;
    # the unique index above makes them stable ids.
    op.add_column(
        "storyboards",
        sa.Column("media_generation_token", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("storyboards", sa.Column("first_frame_artifact_id", sa.String(36)))
    op.add_column("storyboards", sa.Column("video_artifact_id", sa.String(36)))
    op.add_column("storyboards", sa.Column("composed_artifact_id", sa.String(36)))
    op.add_column(
        "storyboards",
        sa.Column("qc_status", sa.String(30), nullable=False, server_default="qc_pending"),
    )
    op.add_column(
        "storyboards",
        sa.Column("qc_attempts", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_index(
        "ix_storyboards_media_generation",
        "storyboards",
        ["episode_id", "media_generation_token"],
    )
    op.create_index(
        "ix_storyboards_first_frame_artifact",
        "storyboards",
        ["first_frame_artifact_id"],
    )
    op.create_index(
        "ix_storyboards_video_artifact",
        "storyboards",
        ["video_artifact_id"],
    )
    op.create_index(
        "ix_storyboards_composed_artifact",
        "storyboards",
        ["composed_artifact_id"],
    )

    # --- provider_capability_profiles --------------------------------------
    op.create_table(
        "provider_capability_profiles",
        sa.Column("version", sa.String(96), primary_key=True),
        sa.Column("provider", sa.String(60), nullable=False),
        sa.Column("service_type", sa.String(10), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("endpoint_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="draft"),
        sa.Column(
            "accepts_reference_images", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "accepts_data_uri", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("max_reference_images", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_single_wire_bytes", sa.Integer(), nullable=False),
        sa.Column("max_request_body_bytes", sa.Integer(), nullable=False),
        sa.Column("combined_input_mode", sa.String(20), nullable=False),
        sa.Column("seed", sa.Integer()),
        sa.Column("max_parallel_requests", sa.Integer()),
        sa.Column("min_start_interval_ms", sa.Integer()),
        sa.Column("probe_results", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("verified_at", sa.DateTime()),
        sa.Column("retired_at", sa.DateTime()),
        sa.CheckConstraint("service_type IN ('image','video')", name="ck_profile_service_type"),
        sa.CheckConstraint(
            "status IN ('draft','verified','retired')", name="ck_profile_status"
        ),
        sa.CheckConstraint("max_reference_images >= 0", name="ck_profile_z_nonneg"),
        sa.CheckConstraint("max_single_wire_bytes > 0", name="ck_profile_y_pos"),
        sa.CheckConstraint(
            "max_request_body_bytes >= max_single_wire_bytes", name="ck_profile_x_ge_y"
        ),
        sa.CheckConstraint(
            "combined_input_mode IN ('first_frame_only','refs_only','both')",
            name="ck_profile_combined_mode",
        ),
    )
    # At most one verified profile per typed tuple.
    op.create_index(
        "uq_profile_verified_tuple",
        "provider_capability_profiles",
        ["provider", "service_type", "model", "endpoint_hash"],
        unique=True,
        sqlite_where=sa.text("status = 'verified'"),
    )

    # --- generation_attempts -----------------------------------------------
    op.create_table(
        "generation_attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "operation_key",
            sa.String(200),
            sa.ForeignKey("task_leases.operation_key"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("idempotency_key", sa.String(160), nullable=False),
        sa.Column("provider_request_id", sa.String(120)),
        sa.Column("state", sa.String(20), nullable=False, server_default="prepared"),
        sa.Column("request_sha256", sa.String(64)),
        sa.Column("wire_bytes", sa.Integer()),
        sa.Column("error_code", sa.String(60)),
        sa.Column("billed_at", sa.DateTime()),
        sa.Column("submitted_at", sa.DateTime()),
        sa.Column("completed_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("attempt >= 0", name="ck_attempt_nonneg"),
        sa.CheckConstraint(
            "state IN ('prepared','submitted','reconciling','succeeded','failed','unknown')",
            name="ck_attempt_state",
        ),
        sa.UniqueConstraint("operation_key", "attempt", name="uq_attempt_operation_attempt"),
        sa.UniqueConstraint("idempotency_key", name="uq_attempt_idempotency"),
    )
    op.create_index(
        "ix_generation_attempts_operation",
        "generation_attempts",
        ["operation_key"],
    )

    # --- media_artifact_refs ------------------------------------------------
    op.create_table(
        "media_artifact_refs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "artifact_id",
            sa.String(36),
            sa.ForeignKey("asset_provenance.artifact_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("character_id", sa.Integer(), sa.ForeignKey("characters.id")),
        sa.Column("ref_sheet_revision", sa.Integer()),
        sa.Column("ref_sheet_view_id", sa.String(36), sa.ForeignKey("character_views.id")),
        sa.Column("ref_upload_id", sa.String(36)),
        sa.Column("source_artifact_id", sa.String(36), sa.ForeignKey("asset_provenance.artifact_id")),
        sa.Column("ref_asset_sha256", sa.String(64), nullable=False),
        sa.Column("ref_kind", sa.String(20), nullable=False),
        sa.Column("disposition", sa.String(10), nullable=False),
        sa.Column("drop_reason", sa.String(60)),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.CheckConstraint(
            "ref_kind IN ('sheet_view','upload','previous_frame','source_artifact')",
            name="ck_ref_kind",
        ),
        sa.CheckConstraint(
            "disposition IN ('kept','dropped')", name="ck_ref_disposition"
        ),
        sa.CheckConstraint(
            "disposition != 'dropped' OR drop_reason IS NOT NULL",
            name="ck_ref_drop_reason",
        ),
        sa.CheckConstraint(
            "ref_kind != 'sheet_view' OR ("
            "character_id IS NOT NULL AND ref_sheet_revision IS NOT NULL AND "
            "ref_sheet_view_id IS NOT NULL AND ref_asset_sha256 IS NOT NULL)",
            name="ck_ref_sheet_view_fields",
        ),
        sa.CheckConstraint(
            "ref_kind != 'upload' OR ("
            "character_id IS NOT NULL AND ref_upload_id IS NOT NULL AND "
            "ref_asset_sha256 IS NOT NULL)",
            name="ck_ref_upload_fields",
        ),
        sa.CheckConstraint(
            "ref_kind NOT IN ('previous_frame','source_artifact') OR ("
            "source_artifact_id IS NOT NULL AND ref_asset_sha256 IS NOT NULL)",
            name="ck_ref_source_fields",
        ),
    )
    op.create_index(
        "ix_media_refs_character_revision",
        "media_artifact_refs",
        ["character_id", "ref_sheet_revision"],
    )
    op.create_index(
        "ix_media_refs_artifact",
        "media_artifact_refs",
        ["artifact_id"],
    )
    op.create_index(
        "ix_media_refs_source_artifact",
        "media_artifact_refs",
        ["source_artifact_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_media_refs_source_artifact", table_name="media_artifact_refs")
    op.drop_index("ix_media_refs_artifact", table_name="media_artifact_refs")
    op.drop_index("ix_media_refs_character_revision", table_name="media_artifact_refs")
    op.drop_table("media_artifact_refs")

    op.drop_index("ix_generation_attempts_operation", table_name="generation_attempts")
    op.drop_table("generation_attempts")

    op.drop_index("uq_profile_verified_tuple", table_name="provider_capability_profiles")
    op.drop_table("provider_capability_profiles")

    op.drop_index("ix_storyboards_composed_artifact", table_name="storyboards")
    op.drop_index("ix_storyboards_video_artifact", table_name="storyboards")
    op.drop_index("ix_storyboards_first_frame_artifact", table_name="storyboards")
    op.drop_index("ix_storyboards_media_generation", table_name="storyboards")
    op.drop_column("storyboards", "qc_attempts")
    op.drop_column("storyboards", "qc_status")
    op.drop_column("storyboards", "composed_artifact_id")
    op.drop_column("storyboards", "video_artifact_id")
    op.drop_column("storyboards", "first_frame_artifact_id")
    op.drop_column("storyboards", "media_generation_token")

    op.drop_index("uq_asset_current_project_kind", table_name="asset_provenance")
    op.drop_index("uq_asset_current_episode_kind", table_name="asset_provenance")
    op.drop_index("uq_asset_current_storyboard_kind", table_name="asset_provenance")
    op.drop_index("ix_asset_provenance_task", table_name="asset_provenance")
    op.drop_index("ix_asset_provenance_episode_kind", table_name="asset_provenance")
    op.drop_index("ix_asset_provenance_storyboard_kind", table_name="asset_provenance")
    op.drop_index("uq_asset_provenance_artifact_id", table_name="asset_provenance")
    op.drop_column("asset_provenance", "metadata")
