"""Independent production worker process entrypoint.

Usage:
  python -m app.worker_main
  python -m app.worker_main --check
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from typing import Optional, Sequence

from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, select, text

from .config import get_settings
from .database import get_engine, get_session_factory
from .migrations import HEAD_REVISION, classify_database
from .models.character_consistency import TaskLease
from .services.task_worker import GLOBAL_WORKER_LEASE_KEY, build_default_worker


WORKER_SCHEMA_NOT_READY = "WORKER_SCHEMA_NOT_READY"


def _current_revision(db_url: str) -> Optional[str]:
    sync_url = db_url.replace("sqlite+aiosqlite://", "sqlite://", 1)
    engine = create_engine(sync_url)
    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            return context.get_current_revision()
    finally:
        engine.dispose()


async def check_worker_ready() -> int:
    """Validate imports, schema head, and readable global lease without claiming."""
    settings = get_settings()
    _ = classify_database(settings.database_url)

    try:
        revision = _current_revision(settings.database_url)
    except Exception as exc:  # noqa: BLE001
        print(f"{WORKER_SCHEMA_NOT_READY}: cannot read alembic revision ({exc})")
        return 2

    if revision != HEAD_REVISION:
        print(
            f"{WORKER_SCHEMA_NOT_READY}: revision={revision!r} expected={HEAD_REVISION!r}"
        )
        return 2

    factory = get_session_factory()
    lease_status: str | None = None
    lease_until = None
    lease_worker_id: str | None = None
    async with factory() as session:
        row = (
            await session.execute(
                select(TaskLease).where(
                    TaskLease.operation_key == GLOBAL_WORKER_LEASE_KEY
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            lease_status = row.status
            lease_until = row.lease_until
            lease_worker_id = row.worker_id
        await session.execute(text("SELECT 1"))
        await session.rollback()

    now = datetime.utcnow()
    if (
        lease_status in {"pending", "leased", "processing"}
        and lease_until
        and lease_until > now
    ):
        print(f"WORKER_READY running worker_id={lease_worker_id}")
    else:
        print("WORKER_READY")
    return 0


async def run_worker() -> int:
    factory = get_session_factory()
    get_engine()
    worker = build_default_worker(factory)
    await worker.run_forever(poll_seconds=2.0)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.worker_main")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate schema/lease readability without claiming or running handlers",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.check:
        return asyncio.run(check_worker_ready())
    return asyncio.run(run_worker())


if __name__ == "__main__":
    sys.exit(main())
