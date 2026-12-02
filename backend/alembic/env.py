"""Alembic migration environment for DramaForge (P0-A).

URL resolution order (no implicit production fallback):
1. ``DRAMAFORGE_ALEMBIC_URL`` environment variable.
2. ``sqlalchemy.url`` main option set programmatically by the bootstrap.

If neither is provided the run fails loudly instead of silently touching the
production database.
"""
from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, event, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# We hand-write migrations, so no autogenerate metadata is required.
target_metadata = None


def _resolve_url() -> str:
    url = os.environ.get("DRAMAFORGE_ALEMBIC_URL")
    if url:
        return url
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    raise RuntimeError(
        "No database URL for Alembic. Set DRAMAFORGE_ALEMBIC_URL or the "
        "sqlalchemy.url main option before running migrations."
    )


def _enable_sqlite_fk(dbapi_connection, connection_record):  # noqa: ARG001
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def run_migrations_offline() -> None:
    url = _resolve_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _resolve_url()
    engine = create_engine(url, poolclass=pool.NullPool, future=True)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _enable_sqlite_fk)

    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
