"""Alembic bootstrap launcher (P0-A / P0-V2-5).

Two mutually-exclusive bootstrap paths plus the ordinary managed upgrade:

* pristine  - no ``alembic_version`` and no business tables -> upgrade head
              (create everything from scratch, never ``create_all``).
* legacy    - business tables but no ``alembic_version`` -> verify the schema
              fingerprint, back up, ``stamp 0001``, then upgrade head.
* managed   - ``alembic_version`` present -> validate revision, upgrade head.

Any database that has *some* business tables but does not match the baseline
fingerprint is refused (``SCHEMA_FINGERPRINT_MISMATCH``); an ``alembic_version``
table with no/unknown revision is refused (``MIGRATION_BOOTSTRAP_AMBIGUOUS``).
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Dict, Optional, Set

from alembic import command
from alembic.config import Config

from app.services.sqlite_backup import create_preupgrade_backup

BASE_DIR = Path(__file__).resolve().parent.parent.parent  # -> backend/
ALEMBIC_DIR = BASE_DIR / "alembic"
ALEMBIC_INI = BASE_DIR / "alembic.ini"

BASELINE_REVISION = "0001_existing_schema"
V3_REVISION = "0002_character_consistency_v3"
P0C_REVISION = "0003_character_consistency_p0c"
RUNTIME_REVISION = "0004_local_stable_production"
HEAD_REVISION = "0008_comic_qc_detail"
KNOWN_REVISIONS = {
    BASELINE_REVISION,
    V3_REVISION,
    P0C_REVISION,
    RUNTIME_REVISION,
    "0005_repair_media_artifact_indexes",
    "0006_video_task_restart_recovery",
    "0007_video_failure_transparency",
    HEAD_REVISION,
}

# Column-name fingerprint of the 11 pre-Alembic tables. Fingerprint match means
# every baseline column is present (extra columns are tolerated; a *missing*
# baseline table or column is a hard mismatch).
BASELINE_SCHEMA: Dict[str, Set[str]] = {
    "projects": {
        "id", "title", "description", "genre", "audience", "tone", "ending_type",
        "total_episodes", "language", "production_mode", "status", "story_structure",
        "created_at", "updated_at",
    },
    "episodes": {
        "id", "project_id", "episode_number", "title", "outline", "script_content",
        "summary", "quality_score", "review_notes", "status", "created_at", "updated_at",
    },
    "characters": {
        "id", "project_id", "name", "role_type", "role_description", "age", "appearance",
        "personality", "motivation", "conflict", "satisfaction_role", "catchphrase",
        "image_prompt", "image_url", "reference_images", "voice_style", "voice_provider",
        "voice_id", "sort_order", "created_at", "updated_at",
    },
    "scenes": {
        "id", "project_id", "name", "location", "time_of_day", "description",
        "atmosphere", "image_prompt", "image_url", "created_at", "updated_at",
    },
    "storyboards": {
        "id", "episode_id", "scene_id", "shot_number", "title", "shot_type", "angle",
        "movement", "action", "dialogue", "description", "duration", "image_prompt",
        "video_prompt", "bgm_prompt", "sound_effect", "first_frame_image",
        "last_frame_image", "video_url", "tts_audio_url", "subtitle_url",
        "composed_video_url", "current_video_task_id", "current_video_run_id",
        "motion", "layers", "status", "created_at", "updated_at",
    },
    "storyboard_characters": {"storyboard_id", "character_id"},
    "tasks": {
        "id", "task_type", "task_name", "project_id", "episode_id", "storyboard_id",
        "status", "progress", "total_steps", "error_message", "result", "started_at",
        "completed_at", "created_at",
    },
    "ai_configs": {
        "id", "name", "provider", "base_url", "api_key", "model", "endpoint",
        "service_type", "is_default", "priority", "extra_params", "created_at", "updated_at",
    },
    "comic_production_runs": {
        "id", "episode_id", "stage", "mode", "status", "scope", "shot_numbers",
        "total_count", "completed_count", "failed_count", "current_item", "progress",
        "input_signature", "parameters", "output_summary", "error_code", "error_message",
        "error_detail", "error_context", "log_events", "started_at", "completed_at",
        "created_at",
    },
    "comic_production_artifacts": {
        "id", "episode_id", "run_id", "stage", "kind", "storyboard_id", "shot_number",
        "url", "metadata", "is_current", "is_stale", "stale_reason", "created_at",
    },
    "autopilot_plans": {
        "id", "name", "enabled", "run_time", "project_id", "title_seed", "premise_seed",
        "genre", "audience", "tone", "ending_type", "total_episodes", "next_episode",
        "episodes_per_run", "depth", "auto_review", "auto_polish",
        "include_character_images", "include_tts", "include_bgm", "include_ai_watermark",
        "generate_publish_pack", "include_cover_image", "auto_repair", "last_run_task_id",
        "last_run_at", "last_run_date", "created_at", "updated_at",
    },
}


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class BootstrapError(RuntimeError):
    code = "BOOTSTRAP_ERROR"


class SchemaFingerprintMismatch(BootstrapError):
    code = "SCHEMA_FINGERPRINT_MISMATCH"


class MigrationBootstrapAmbiguous(BootstrapError):
    code = "MIGRATION_BOOTSTRAP_AMBIGUOUS"


class AlembicUpgradeFailed(BootstrapError):
    code = "ALEMBIC_UPGRADE_FAILED"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _sqlite_path_from_url(db_url: str) -> Optional[str]:
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if db_url.startswith(prefix):
            return db_url[len(prefix):]
    return None


def to_sync_url(db_url: str) -> str:
    return db_url.replace("sqlite+aiosqlite://", "sqlite://", 1)


def make_alembic_config(db_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    cfg.set_main_option("sqlalchemy.url", to_sync_url(db_url))
    return cfg


def _business_tables(conn: sqlite3.Connection) -> Set[str]:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
    )
    return {r[0] for r in cur.fetchall()}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    )
    return cur.fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> Set[str]:
    cur = conn.execute(f"PRAGMA table_info({table})")
    return {r[1] for r in cur.fetchall()}


def classify_database(db_url: str) -> str:
    """Return one of ``pristine`` / ``legacy`` / ``managed``."""
    path = _sqlite_path_from_url(db_url)
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        return "pristine"
    conn = sqlite3.connect(path)
    try:
        if _has_table(conn, "alembic_version"):
            return "managed"
        return "pristine" if not _business_tables(conn) else "legacy"
    finally:
        conn.close()


def verify_legacy_fingerprint(db_url: str) -> None:
    """Raise :class:`SchemaFingerprintMismatch` unless the legacy schema matches."""
    path = _sqlite_path_from_url(db_url)
    conn = sqlite3.connect(path)
    diffs = []
    try:
        present = _business_tables(conn)
        for table, expected_cols in BASELINE_SCHEMA.items():
            if table not in present:
                diffs.append(f"missing table: {table}")
                continue
            missing = expected_cols - _columns(conn, table)
            if missing:
                diffs.append(f"{table} missing columns: {sorted(missing)}")
    finally:
        conn.close()
    if diffs:
        raise SchemaFingerprintMismatch(
            "legacy schema does not match baseline 0001_existing_schema:\n  "
            + "\n  ".join(diffs)
        )


def _managed_revision(db_url: str) -> Optional[str]:
    path = _sqlite_path_from_url(db_url)
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute("SELECT version_num FROM alembic_version")
        rows = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    if not rows:
        return None
    return rows[0]


def _backup_sqlite(db_url: str) -> Optional[str]:
    """Legacy bootstrap backup via verified pre-upgrade snapshot service.

    Also writes ``{db}.bak.bootstrap`` so existing callers/tests that look for
    the stable legacy path continue to work.
    """
    record = create_preupgrade_backup(db_url)
    if record is None:
        return None
    path = _sqlite_path_from_url(db_url)
    if path:
        legacy = f"{path}.bak.bootstrap"
        # Stable name expected by the legacy bootstrap path; content matches
        # the verified snapshot (same SHA-256).
        shutil.copy2(record.path, legacy)
        return legacy
    return str(record.path)


def _upgrade_head(cfg: Config) -> None:
    try:
        command.upgrade(cfg, "head")
    except Exception as exc:  # noqa: BLE001 - re-raise with a stable code
        raise AlembicUpgradeFailed(f"alembic upgrade head failed: {exc}") from exc


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def bootstrap_database(db_url: str, *, backup: bool = True) -> str:
    """Bring ``db_url`` to head via the correct bootstrap path.

    Returns the path taken: ``pristine`` / ``legacy`` / ``managed``.
    """
    path = classify_database(db_url)
    cfg = make_alembic_config(db_url)

    if path == "managed":
        current = _managed_revision(db_url)
        if current is None or current not in KNOWN_REVISIONS:
            raise MigrationBootstrapAmbiguous(
                f"alembic_version present with unknown/empty revision: {current!r}"
            )
        if current != HEAD_REVISION and backup:
            create_preupgrade_backup(db_url)
        _upgrade_head(cfg)
        return "managed"

    if path == "pristine":
        _upgrade_head(cfg)
        return "pristine"

    # legacy
    verify_legacy_fingerprint(db_url)
    if backup:
        _backup_sqlite(db_url)
    command.stamp(cfg, BASELINE_REVISION)
    _upgrade_head(cfg)
    return "legacy"


__all__ = [
    "bootstrap_database",
    "classify_database",
    "verify_legacy_fingerprint",
    "make_alembic_config",
    "to_sync_url",
    "BASELINE_SCHEMA",
    "BASELINE_REVISION",
    "V3_REVISION",
    "P0C_REVISION",
    "RUNTIME_REVISION",
    "HEAD_REVISION",
    "KNOWN_REVISIONS",
    "BootstrapError",
    "SchemaFingerprintMismatch",
    "MigrationBootstrapAmbiguous",
    "AlembicUpgradeFailed",
]
