"""数据库配置"""

import asyncio

import re

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from .config import get_settings

# Centralized SQLite busy timeout (milliseconds).
SQLITE_BUSY_TIMEOUT_MS = 30_000


class Base(DeclarativeBase):
    pass


_engine = None
_session_factory = None


def _apply_sqlite_pragmas(dbapi_connection, connection_record) -> None:
    """Enable WAL / FK / busy timeout on every SQLite connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    finally:
        cursor.close()


def get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(
            settings.database_url,
            echo=settings.debug,
        )
        if settings.database_url.startswith("sqlite"):
            event.listen(_engine.sync_engine, "connect", _apply_sqlite_pragmas)
    return _engine


def get_session_factory():
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), class_=AsyncSession, expire_on_commit=False)
    return _session_factory


async def get_db() -> AsyncSession:
    """FastAPI 依赖注入用"""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db():
    """初始化数据库表"""
    from .models.project import Project, Episode  # noqa
    from .models.character import Character, Scene  # noqa
    from .models.storyboard import Storyboard  # noqa
    from .models.task import Task, AIConfig  # noqa
    from .models.comic_production import ComicProductionRun, ComicProductionArtifact  # noqa
    from .models.quality_production import (  # noqa
        ArtifactVersion,
        FinalMediaReportRecord,
        ProductionJob,
        QualityFindingRecord,
        ReviewItemRecord,
    )
    from .models.task_event import TaskEvent  # noqa
    from .migrations import bootstrap_database

    # Alembic owns the durable schema.  Run it before opening the async engine
    # so databases that were stamped but missed an index are repaired before
    # any API request can write media provenance.
    settings = get_settings()
    await asyncio.to_thread(bootstrap_database, settings.database_url, backup=True)

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _run_migrations(conn)


async def _run_migrations(conn):
    """增量迁移：添加缺失的列和约束"""
    await _ensure_review_pending_uniqueness(conn)

    # 给 episodes 表添加唯一约束（如果不存在）
    try:
        await conn.execute(sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_episode_project_number "
            "ON episodes (project_id, episode_number)"
        ))
    except Exception:
        pass

    # 给 tasks 表添加 total_steps 列（如果不存在）
    try:
        await conn.execute(sa.text("ALTER TABLE tasks ADD COLUMN total_steps INTEGER DEFAULT 0"))
    except Exception:
        pass  # 列已存在

    # 给 episodes 表添加 summary 列（如果不存在）
    try:
        await conn.execute(sa.text("ALTER TABLE episodes ADD COLUMN summary TEXT"))
    except Exception:
        pass  # 列已存在

    # 自动制片日更计划（不用 SQLAlchemy 模型，保持轻量可迁移）
    try:
        await conn.execute(sa.text("""
            CREATE TABLE IF NOT EXISTS autopilot_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '默认日更计划',
                enabled INTEGER NOT NULL DEFAULT 0,
                run_time TEXT NOT NULL DEFAULT '09:00',
                project_id INTEGER,
                title_seed TEXT DEFAULT '',
                premise_seed TEXT DEFAULT '',
                genre TEXT DEFAULT '都市情感',
                audience TEXT DEFAULT '女频',
                tone TEXT DEFAULT '爽燃',
                ending_type TEXT DEFAULT '大团圆',
                total_episodes INTEGER NOT NULL DEFAULT 24,
                next_episode INTEGER NOT NULL DEFAULT 1,
                episodes_per_run INTEGER NOT NULL DEFAULT 1,
                depth TEXT NOT NULL DEFAULT 'storyboard',
                auto_review INTEGER NOT NULL DEFAULT 1,
                auto_polish INTEGER NOT NULL DEFAULT 0,
                include_character_images INTEGER NOT NULL DEFAULT 0,
                include_tts INTEGER NOT NULL DEFAULT 1,
                include_bgm INTEGER NOT NULL DEFAULT 1,
                include_ai_watermark INTEGER NOT NULL DEFAULT 1,
                generate_publish_pack INTEGER NOT NULL DEFAULT 1,
                include_cover_image INTEGER NOT NULL DEFAULT 0,
                auto_repair INTEGER NOT NULL DEFAULT 1,
                last_run_task_id INTEGER,
                last_run_at TEXT,
                last_run_date TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """))
    except Exception:
        pass

    for column_sql in [
        "ALTER TABLE autopilot_plans ADD COLUMN generate_publish_pack INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE autopilot_plans ADD COLUMN include_cover_image INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE autopilot_plans ADD COLUMN auto_repair INTEGER NOT NULL DEFAULT 1",
    ]:
        try:
            await conn.execute(sa.text(column_sql))
        except Exception:
            pass

    # 漫剧：Project.production_mode / Storyboard.motion / Storyboard.layers
    for column_sql in [
        "ALTER TABLE projects ADD COLUMN production_mode VARCHAR(10) DEFAULT 'video'",
        "ALTER TABLE storyboards ADD COLUMN motion JSON",
        "ALTER TABLE storyboards ADD COLUMN layers JSON",
        "ALTER TABLE storyboards ADD COLUMN current_video_task_id VARCHAR(200)",
        "ALTER TABLE storyboards ADD COLUMN current_video_run_id VARCHAR(36)",
        "ALTER TABLE storyboards ADD COLUMN current_video_config_id INTEGER",
        "ALTER TABLE storyboards ADD COLUMN current_video_provider VARCHAR(50)",
        "ALTER TABLE storyboards ADD COLUMN current_video_model VARCHAR(100)",
        "ALTER TABLE storyboards ADD COLUMN video_failure_code VARCHAR(50)",
        "ALTER TABLE storyboards ADD COLUMN video_failure_message TEXT",
        "ALTER TABLE storyboards ADD COLUMN video_failure_details JSON",
        "ALTER TABLE storyboards ADD COLUMN video_candidate_url VARCHAR(500)",
    ]:
        try:
            await conn.execute(sa.text(column_sql))
        except Exception:
            pass  # 列已存在

    # 角色一致性 v3（character consistency）：characters 扩列 + tasks 运行时字段。
    # 正式 schema 由 Alembic 0002 管理；此处保持既有幂等自愈模式，使运行中的
    # 库在下次启动时补齐新列，不影响已跑通功能。
    for column_sql in [
        "ALTER TABLE characters ADD COLUMN costume TEXT",
        "ALTER TABLE characters ADD COLUMN hairstyle TEXT",
        "ALTER TABLE characters ADD COLUMN accessories TEXT",
        "ALTER TABLE characters ADD COLUMN sheet_phase VARCHAR(20) NOT NULL DEFAULT 'none'",
        "ALTER TABLE characters ADD COLUMN sheet_revision INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE characters ADD COLUMN sheet_row_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE characters ADD COLUMN face_anchor_status VARCHAR(20) NOT NULL DEFAULT 'none'",
        "ALTER TABLE characters ADD COLUMN sheet_locked_at DATETIME",
        "ALTER TABLE tasks ADD COLUMN payload JSON",
        "ALTER TABLE tasks ADD COLUMN checkpoint JSON",
        "ALTER TABLE tasks ADD COLUMN capability_profile_version VARCHAR(64)",
    ]:
        try:
            await conn.execute(sa.text(column_sql))
        except Exception:
            pass  # 列已存在

    # 角色一致性 P0-C（Alembic 0003）：storyboards 媒体契约列。
    # create_all 不会给已有表加列；quality / media_artifact 查询会直接读这些字段。
    for column_sql in [
        "ALTER TABLE storyboards ADD COLUMN media_generation_token INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE storyboards ADD COLUMN first_frame_artifact_id VARCHAR(36)",
        "ALTER TABLE storyboards ADD COLUMN video_artifact_id VARCHAR(36)",
        "ALTER TABLE storyboards ADD COLUMN composed_artifact_id VARCHAR(36)",
        "ALTER TABLE storyboards ADD COLUMN qc_status VARCHAR(30) NOT NULL DEFAULT 'qc_pending'",
        "ALTER TABLE storyboards ADD COLUMN qc_attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE storyboards ADD COLUMN qc_detail JSON",
    ]:
        try:
            await conn.execute(sa.text(column_sql))
        except Exception:
            pass  # 列已存在

    # local stable production runtime（Alembic 0004）
    for column_sql in [
        "ALTER TABLE tasks ADD COLUMN current_stage VARCHAR(40)",
        "ALTER TABLE tasks ADD COLUMN waiting_reason VARCHAR(60)",
        "ALTER TABLE tasks ADD COLUMN next_run_at DATETIME",
        "ALTER TABLE tasks ADD COLUMN cancel_requested_at DATETIME",
        "ALTER TABLE tasks ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE tasks ADD COLUMN updated_at DATETIME",
        "ALTER TABLE comic_production_runs ADD COLUMN task_id INTEGER",
        "ALTER TABLE comic_production_runs ADD COLUMN state_version INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE comic_production_runs ADD COLUMN updated_at DATETIME",
        "ALTER TABLE generation_attempts ADD COLUMN next_poll_at DATETIME",
        "ALTER TABLE generation_attempts ADD COLUMN last_polled_at DATETIME",
        "ALTER TABLE generation_attempts ADD COLUMN reconcile_reason VARCHAR(120)",
        "ALTER TABLE generation_attempts ADD COLUMN retry_after_seconds INTEGER",
    ]:
        try:
            await conn.execute(sa.text(column_sql))
        except Exception:
            pass

    for index_sql in [
        "CREATE INDEX IF NOT EXISTS ix_storyboards_media_generation "
        "ON storyboards (episode_id, media_generation_token)",
        "CREATE INDEX IF NOT EXISTS ix_storyboards_first_frame_artifact "
        "ON storyboards (first_frame_artifact_id)",
        "CREATE INDEX IF NOT EXISTS ix_storyboards_video_artifact "
        "ON storyboards (video_artifact_id)",
        "CREATE INDEX IF NOT EXISTS ix_storyboards_composed_artifact "
        "ON storyboards (composed_artifact_id)",
        "CREATE INDEX IF NOT EXISTS ix_tasks_status_next_run_at "
        "ON tasks (status, next_run_at)",
        "CREATE INDEX IF NOT EXISTS ix_comic_runs_task_id_status "
        "ON comic_production_runs (task_id, status)",
        "CREATE INDEX IF NOT EXISTS ix_task_events_task_id_id "
        "ON task_events (task_id, id)",
    ]:
        try:
            await conn.execute(sa.text(index_sql))
        except Exception:
            pass

    try:
        await conn.execute(sa.text("""
            CREATE TABLE IF NOT EXISTS task_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                run_id VARCHAR(36),
                event_type VARCHAR(60) NOT NULL,
                level VARCHAR(20) NOT NULL DEFAULT 'info',
                message TEXT NOT NULL,
                stage VARCHAR(40),
                shot_number INTEGER,
                context JSON,
                created_at DATETIME NOT NULL,
                FOREIGN KEY(task_id) REFERENCES tasks (id)
            )
        """))
    except Exception:
        pass


async def _ensure_review_pending_uniqueness(conn):
    """Non-destructively upgrade legacy review queues to fail closed on races."""

    constraint_name = "uq_review_pending_artifact"
    expected_columns = ("job_id", "current_artifact_id", "pending_marker")
    expected_expression = "casewhenstatus='pending'then1elsenullend"

    def inspect_review_schema(sync_connection):
        inspector = sa.inspect(sync_connection)
        if "review_items" not in inspector.get_table_names():
            return {}, []
        columns = {
            item["name"]: item for item in inspector.get_columns("review_items")
        }
        database_objects = [
            {
                "name": item.get("name"),
                "columns": tuple(item.get("column_names") or ()),
                "unique": True,
                "partial": False,
            }
            for item in inspector.get_unique_constraints("review_items")
        ]
        database_objects.extend(
            {
                "name": item.get("name"),
                "columns": tuple(item.get("column_names") or ()),
                "unique": bool(item.get("unique")),
                "partial": any(
                    option.endswith("_where") and value is not None
                    for option, value in (item.get("dialect_options") or {}).items()
                ),
            }
            for item in inspector.get_indexes("review_items")
        )
        return columns, database_objects

    def validate_pending_marker(columns):
        marker = columns.get("pending_marker")
        computed = marker.get("computed") if marker is not None else None
        sqltext = computed.get("sqltext") if isinstance(computed, dict) else None
        expression = "" if sqltext is None else str(sqltext)
        normalised = re.sub(r'[\s`"\[\]()]', "", expression).lower()
        if normalised != expected_expression:
            raise RuntimeError(
                "review_items.pending_marker must be a generated pending-status marker"
            )

    def validate_named_constraint(database_objects):
        matches = [
            item for item in database_objects if item["name"] == constraint_name
        ]
        if not matches:
            raise RuntimeError(
                f"review_items is missing required constraint {constraint_name}"
            )
        if any(
            not item["unique"]
            or item["partial"]
            or item["columns"] != expected_columns
            for item in matches
        ):
            raise RuntimeError(
                f"review_items constraint {constraint_name} has incompatible semantics"
            )

    columns, database_objects = await conn.run_sync(inspect_review_schema)
    if not columns:
        return

    if "pending_marker" not in columns:
        expression = "CASE WHEN status = 'pending' THEN 1 ELSE NULL END"
        dialect = conn.dialect.name
        if dialect == "sqlite":
            column_sql = (
                "ALTER TABLE review_items ADD COLUMN pending_marker INTEGER "
                f"GENERATED ALWAYS AS ({expression}) VIRTUAL"
            )
        else:
            column_sql = (
                "ALTER TABLE review_items ADD COLUMN pending_marker INTEGER "
                f"GENERATED ALWAYS AS ({expression}) STORED"
            )
        await conn.execute(sa.text(column_sql))

    columns, database_objects = await conn.run_sync(inspect_review_schema)
    validate_pending_marker(columns)

    named_objects = [
        item for item in database_objects if item["name"] == constraint_name
    ]
    if named_objects:
        validate_named_constraint(database_objects)
        return

    try:
        # Do not delete or rewrite legacy rows.  Existing duplicate pending
        # reviews make startup fail here, preserving the invariant explicitly.
        await conn.execute(
            sa.text(
                f"CREATE UNIQUE INDEX {constraint_name} "
                "ON review_items (job_id, current_artifact_id, pending_marker)"
            )
        )
    except sa.exc.SQLAlchemyError as exc:
        raise RuntimeError(
            f"could not establish review_items constraint {constraint_name}"
        ) from exc

    _, database_objects = await conn.run_sync(inspect_review_schema)
    validate_named_constraint(database_objects)
