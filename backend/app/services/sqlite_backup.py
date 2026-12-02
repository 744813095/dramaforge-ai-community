"""Verified SQLite pre-upgrade backup snapshots."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class BackupRecord:
    path: Path
    manifest_path: Path
    sha256: str
    size_bytes: int


def _sqlite_path_from_url(db_url: str) -> Optional[Path]:
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if db_url.startswith(prefix):
            raw = db_url[len(prefix) :]
            if not raw or raw == ":memory:":
                return None
            return Path(raw)
    return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def create_preupgrade_backup(
    db_url: str, *, backup_dir: Path | None = None
) -> BackupRecord | None:
    """Return a verified SQLite snapshot, or None for a missing/pristine DB."""
    source = _sqlite_path_from_url(db_url)
    if source is None or not source.exists() or source.stat().st_size == 0:
        return None

    target_dir = Path(backup_dir) if backup_dir is not None else source.parent
    target_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    suffix = uuid.uuid4().hex[:12]
    final_name = f"{source.stem}.preupgrade.{stamp}.{suffix}.db"
    final_path = target_dir / final_name
    manifest_path = target_dir / f"{final_name}.manifest.json"
    temp_path = target_dir / f".{final_name}.{suffix}.tmp"

    try:
        with sqlite3.connect(str(source)) as src_conn:
            with sqlite3.connect(str(temp_path)) as dst_conn:
                src_conn.backup(dst_conn)
                dst_conn.commit()
        # Ensure bytes are durable before hashing/rename.
        with temp_path.open("rb+") as handle:
            handle.flush()
            os.fsync(handle.fileno())

        digest = sha256_file(temp_path)
        size_bytes = temp_path.stat().st_size
        os.replace(temp_path, final_path)

        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        manifest = {
            "source_path": str(source.resolve()),
            "backup_path": str(final_path.resolve()),
            "sha256": digest,
            "size_bytes": size_bytes,
            "created_at": created_at,
        }
        manifest_tmp = target_dir / f".{manifest_path.name}.{suffix}.tmp"
        manifest_tmp.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        with manifest_tmp.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(manifest_tmp, manifest_path)

        return BackupRecord(
            path=final_path,
            manifest_path=manifest_path,
            sha256=digest,
            size_bytes=size_bytes,
        )
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


__all__ = [
    "BackupRecord",
    "create_preupgrade_backup",
    "sha256_file",
]
