"""Baseline for the schema that predates Alembic.

Creates the 11 tables that make up the DramaForge main database as it existed
before Alembic was introduced. On a pristine database this runs from scratch;
on a legacy database the bootstrap stamps this revision only after the schema
fingerprint proves these definitions already exist.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_existing_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("genre", sa.String(100)),
        sa.Column("audience", sa.String(50)),
        sa.Column("tone", sa.String(50)),
        sa.Column("ending_type", sa.String(50)),
        sa.Column("total_episodes", sa.Integer(), nullable=False),
        sa.Column("language", sa.String(10), nullable=False),
        sa.Column("production_mode", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("story_structure", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "episodes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("episode_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(200)),
        sa.Column("outline", sa.Text()),
        sa.Column("script_content", sa.Text()),
        sa.Column("summary", sa.Text()),
        sa.Column("quality_score", sa.JSON()),
        sa.Column("review_notes", sa.Text()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("project_id", "episode_number", name="uq_episode_project_number"),
    )
    op.create_table(
        "characters",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("role_type", sa.String(50)),
        sa.Column("role_description", sa.Text()),
        sa.Column("age", sa.String(50)),
        sa.Column("appearance", sa.Text()),
        sa.Column("personality", sa.Text()),
        sa.Column("motivation", sa.Text()),
        sa.Column("conflict", sa.Text()),
        sa.Column("satisfaction_role", sa.Text()),
        sa.Column("catchphrase", sa.String(200)),
        sa.Column("image_prompt", sa.Text()),
        sa.Column("image_url", sa.String(500)),
        sa.Column("reference_images", sa.JSON()),
        sa.Column("voice_style", sa.String(100)),
        sa.Column("voice_provider", sa.String(50)),
        sa.Column("voice_id", sa.String(100)),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "scenes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("location", sa.String(200)),
        sa.Column("time_of_day", sa.String(50)),
        sa.Column("description", sa.Text()),
        sa.Column("atmosphere", sa.Text()),
        sa.Column("image_prompt", sa.Text()),
        sa.Column("image_url", sa.String(500)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "storyboards",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("episode_id", sa.Integer(), sa.ForeignKey("episodes.id"), nullable=False),
        sa.Column("scene_id", sa.Integer(), sa.ForeignKey("scenes.id")),
        sa.Column("shot_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(200)),
        sa.Column("shot_type", sa.String(50)),
        sa.Column("angle", sa.String(50)),
        sa.Column("movement", sa.String(50)),
        sa.Column("action", sa.Text()),
        sa.Column("dialogue", sa.Text()),
        sa.Column("description", sa.Text()),
        sa.Column("duration", sa.Float(), nullable=False),
        sa.Column("image_prompt", sa.Text()),
        sa.Column("video_prompt", sa.Text()),
        sa.Column("bgm_prompt", sa.String(200)),
        sa.Column("sound_effect", sa.String(200)),
        sa.Column("first_frame_image", sa.String(500)),
        sa.Column("last_frame_image", sa.String(500)),
        sa.Column("video_url", sa.String(500)),
        sa.Column("tts_audio_url", sa.String(500)),
        sa.Column("subtitle_url", sa.String(500)),
        sa.Column("composed_video_url", sa.String(500)),
        sa.Column("current_video_task_id", sa.String(200)),
        sa.Column("current_video_run_id", sa.String(36)),
        sa.Column("motion", sa.JSON()),
        sa.Column("layers", sa.JSON()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "storyboard_characters",
        sa.Column("storyboard_id", sa.Integer(), sa.ForeignKey("storyboards.id"), primary_key=True),
        sa.Column("character_id", sa.Integer(), sa.ForeignKey("characters.id"), primary_key=True),
    )
    op.create_table(
        "tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("task_type", sa.String(50), nullable=False),
        sa.Column("task_name", sa.String(200), nullable=False),
        sa.Column("project_id", sa.Integer()),
        sa.Column("episode_id", sa.Integer()),
        sa.Column("storyboard_id", sa.Integer()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("total_steps", sa.Integer(), nullable=False),
        sa.Column("error_message", sa.Text()),
        sa.Column("result", sa.JSON()),
        sa.Column("started_at", sa.DateTime()),
        sa.Column("completed_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "ai_configs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False),
        sa.Column("base_url", sa.String(500), nullable=False),
        sa.Column("api_key", sa.String(500), nullable=False),
        sa.Column("model", sa.String(100)),
        sa.Column("endpoint", sa.String(500)),
        sa.Column("service_type", sa.String(50), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("extra_params", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "comic_production_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("episode_id", sa.Integer(), sa.ForeignKey("episodes.id"), nullable=False),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("mode", sa.String(20)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("shot_numbers", sa.JSON()),
        sa.Column("total_count", sa.Integer(), nullable=False),
        sa.Column("completed_count", sa.Integer(), nullable=False),
        sa.Column("failed_count", sa.Integer(), nullable=False),
        sa.Column("current_item", sa.String(300)),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("input_signature", sa.String(64)),
        sa.Column("parameters", sa.JSON()),
        sa.Column("output_summary", sa.JSON()),
        sa.Column("error_code", sa.String(50)),
        sa.Column("error_message", sa.Text()),
        sa.Column("error_detail", sa.Text()),
        sa.Column("error_context", sa.JSON()),
        sa.Column("log_events", sa.JSON()),
        sa.Column("started_at", sa.DateTime()),
        sa.Column("completed_at", sa.DateTime()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_comic_production_runs_episode_id", "comic_production_runs", ["episode_id"])
    op.create_index("ix_comic_production_runs_stage", "comic_production_runs", ["stage"])
    op.create_index("ix_comic_production_runs_status", "comic_production_runs", ["status"])
    op.create_table(
        "comic_production_artifacts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("episode_id", sa.Integer(), sa.ForeignKey("episodes.id"), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("comic_production_runs.id"), nullable=False),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("storyboard_id", sa.Integer()),
        sa.Column("shot_number", sa.Integer()),
        sa.Column("url", sa.String(1000)),
        sa.Column("metadata", sa.JSON()),
        sa.Column("is_current", sa.Boolean(), nullable=False),
        sa.Column("is_stale", sa.Boolean(), nullable=False),
        sa.Column("stale_reason", sa.String(300)),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_comic_production_artifacts_episode_id", "comic_production_artifacts", ["episode_id"])
    op.create_index("ix_comic_production_artifacts_run_id", "comic_production_artifacts", ["run_id"])
    op.create_index("ix_comic_production_artifacts_stage", "comic_production_artifacts", ["stage"])
    op.create_index("ix_comic_production_artifacts_is_current", "comic_production_artifacts", ["is_current"])
    op.create_index("ix_comic_production_artifacts_is_stale", "comic_production_artifacts", ["is_stale"])
    op.create_table(
        "autopilot_plans",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text(), nullable=False, server_default="默认日更计划"),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("run_time", sa.Text(), nullable=False, server_default="09:00"),
        sa.Column("project_id", sa.Integer()),
        sa.Column("title_seed", sa.Text(), server_default=""),
        sa.Column("premise_seed", sa.Text(), server_default=""),
        sa.Column("genre", sa.Text(), server_default="都市情感"),
        sa.Column("audience", sa.Text(), server_default="女频"),
        sa.Column("tone", sa.Text(), server_default="爽燃"),
        sa.Column("ending_type", sa.Text(), server_default="大团圆"),
        sa.Column("total_episodes", sa.Integer(), nullable=False, server_default="24"),
        sa.Column("next_episode", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("episodes_per_run", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("depth", sa.Text(), nullable=False, server_default="storyboard"),
        sa.Column("auto_review", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("auto_polish", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("include_character_images", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("include_tts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("include_bgm", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("include_ai_watermark", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("generate_publish_pack", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("include_cover_image", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("auto_repair", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_run_task_id", sa.Integer()),
        sa.Column("last_run_at", sa.Text()),
        sa.Column("last_run_date", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.Text(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
    )


def downgrade() -> None:
    op.drop_table("autopilot_plans")
    op.drop_index("ix_comic_production_artifacts_is_stale", table_name="comic_production_artifacts")
    op.drop_index("ix_comic_production_artifacts_is_current", table_name="comic_production_artifacts")
    op.drop_index("ix_comic_production_artifacts_stage", table_name="comic_production_artifacts")
    op.drop_index("ix_comic_production_artifacts_run_id", table_name="comic_production_artifacts")
    op.drop_index("ix_comic_production_artifacts_episode_id", table_name="comic_production_artifacts")
    op.drop_table("comic_production_artifacts")
    op.drop_index("ix_comic_production_runs_status", table_name="comic_production_runs")
    op.drop_index("ix_comic_production_runs_stage", table_name="comic_production_runs")
    op.drop_index("ix_comic_production_runs_episode_id", table_name="comic_production_runs")
    op.drop_table("comic_production_runs")
    op.drop_table("ai_configs")
    op.drop_table("tasks")
    op.drop_table("storyboard_characters")
    op.drop_table("storyboards")
    op.drop_table("scenes")
    op.drop_table("characters")
    op.drop_table("episodes")
    op.drop_table("projects")
