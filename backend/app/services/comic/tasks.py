"""漫剧后台任务（SQLite，与 autopilot 任务库同目录）。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from ...config import DATA_DIR, STORAGE_DIR
from ..public_scrub import scrub_public

_DB = DATA_DIR / "comic_tasks.db"
_OWNER_COLUMNS = {"owner_pid": "INTEGER", "owner_birth": "TEXT", "started_at": "TEXT", "finished_at": "TEXT"}
_INTERRUPTED = "制片进程已中断，可复用已有素材和已受理的视频任务继续"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _conn() -> sqlite3.Connection:
    _DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS comic_tasks (
            id TEXT PRIMARY KEY,
            episode_id INTEGER NOT NULL,
            depth TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            progress INTEGER DEFAULT 0,
            message TEXT,
            result_json TEXT,
            error TEXT,
            created_at TEXT,
            updated_at TEXT,
            owner_pid INTEGER,
            owner_birth TEXT,
            started_at TEXT,
            finished_at TEXT
        )
        """
    )
    # Polling can reach an old database before the first claim of the new server.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(comic_tasks)")}
    if _OWNER_COLUMNS.keys() - columns:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(comic_tasks)")}
        for name, kind in _OWNER_COLUMNS.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE comic_tasks ADD COLUMN {name} {kind}")
    conn.commit()
    return conn


def latest_comic_task(episode_id: int) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        _recover_dead_owners(conn, episode_id=episode_id)
        row = conn.execute(
            "SELECT * FROM comic_tasks WHERE episode_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (episode_id,),
        ).fetchone()
    return _public_task(dict(row)) if row else None


def _process_identity(pid: int) -> tuple[str, str]:
    """Read the process state and birth stamp; unavailable evidence is inconclusive."""
    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, timeout=2,
        )
        fields = result.stdout.strip().split(maxsplit=1)
        if result.returncode == 0 and len(fields) == 2:
            return fields[0], fields[1]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "", ""


@lru_cache(maxsize=1)
def _own_birth(pid: int) -> str:
    return _process_identity(pid)[1]


def _owner_exited(pid: Optional[int], birth: Optional[str]) -> bool:
    if not pid or pid < 1:
        return False
    if pid == os.getpid():
        observed = _own_birth(pid)
        return bool(birth and observed and birth != observed)
    if os.name != "posix":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    state, observed = _process_identity(pid)
    return state.startswith("Z") or bool(birth and observed and birth != observed)


def _recover_dead_owners(conn, *, episode_id=None, task_id=None) -> int:
    where = "status IN ('running','pending') AND owner_pid IS NOT NULL"
    params = ()
    if task_id is not None:
        where += " AND id=?"
        params = (task_id,)
    elif episode_id is not None:
        where += " AND episode_id=?"
        params = (episode_id,)
    rows = conn.execute(f"SELECT id,owner_pid,owner_birth FROM comic_tasks WHERE {where}", params).fetchall()
    changed = 0
    for row in rows:
        if _owner_exited(row["owner_pid"], row["owner_birth"]):
            now = _utc_now()
            changed += conn.execute(
                """UPDATE comic_tasks SET status='failed', message='制片进程已中断', error=?,
                   updated_at=?, finished_at=? WHERE id=? AND status IN ('running','pending')
                   AND owner_pid=? AND owner_birth IS ?""",
                (_INTERRUPTED, now, now, row["id"], row["owner_pid"], row["owner_birth"]),
            ).rowcount
    return changed


def recover_interrupted_comic_tasks() -> int:
    with _conn() as conn:
        return _recover_dead_owners(conn)


def claim_video_submission(account: str, owner: str) -> Optional[dict]:
    """Serialize new POSTs across local projects and worker processes, independently of status GETs."""
    with _conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS video_submission_slots (
            account TEXT PRIMARY KEY, owner TEXT, until REAL NOT NULL, status TEXT, reason TEXT
        )""")
        now = time.time()
        row = conn.execute("SELECT * FROM video_submission_slots WHERE account=?", (account,)).fetchone()
        if row and row["until"] > now:
            return dict(row)
        # Agnes bounds an individual POST at 120s. An abandoned submission lease expires independently.
        conn.execute("INSERT OR REPLACE INTO video_submission_slots VALUES (?,?,?,?,?)",
                     (account, owner, now + 180, "submitting", ""))
        return None


def finish_video_submission(account: str, owner: str, *, until=0, status="", reason="") -> None:
    with _conn() as conn:
        conn.execute("""UPDATE video_submission_slots SET owner=NULL, until=?, status=?, reason=?
                        WHERE account=? AND owner=?""", (until, status, reason, account, owner))


def create_comic_task(episode_id: int, depth: str) -> str:
    task_id, _ = claim_comic_task(episode_id, depth)
    return task_id


def claim_comic_task(episode_id: int, depth: str) -> tuple[str, bool]:
    """Atomically claim an episode job, or return the job already rendering it."""
    task_id = uuid.uuid4().hex[:16]
    now = _utc_now()
    with _conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _recover_dead_owners(conn, episode_id=episode_id)
        active = conn.execute(
            "SELECT id,owner_pid FROM comic_tasks WHERE episode_id=? AND status IN ('running','pending') ORDER BY created_at DESC",
            (episode_id,),
        ).fetchall()
        for row in active:
            if row["owner_pid"]:
                return row["id"], False
            # A pre-PID job has no owner to probe. Only an explicit new claim supersedes it.
            conn.execute("UPDATE comic_tasks SET status='failed',error=?,updated_at=?,finished_at=? WHERE id=?",
                         ("旧版任务未登记制片进程，已由新任务接续", now, now, row["id"]))
        conn.execute(
            """
            INSERT INTO comic_tasks (id, episode_id, depth, status, progress, created_at, updated_at, owner_pid, owner_birth)
            VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, ?)
            """,
            (task_id, episode_id, depth, now, now, os.getpid(), _own_birth(os.getpid()) or None),
        )
    return task_id, True


def update_comic_task(
    task_id: str,
    *,
    status: Optional[str] = None,
    progress: Optional[int] = None,
    message: Optional[str] = None,
    result: Optional[dict] = None,
    error: Optional[str] = None,
) -> bool:
    now = _utc_now()
    with _conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM comic_tasks WHERE id = ?", (task_id,)).fetchone()
        if not row or row["status"] in ("done", "failed"):
            return False
        st = status or row["status"]
        prog = progress if progress is not None else row["progress"]
        msg = message if message is not None else row["message"]
        res_json = json.dumps(result, ensure_ascii=False) if result is not None else row["result_json"]
        err = error if error is not None else row["error"]
        conn.execute(
            """
            UPDATE comic_tasks
            SET status = ?, progress = ?, message = ?, result_json = ?, error = ?, updated_at = ?,
                started_at = COALESCE(started_at, ?), finished_at = COALESCE(finished_at, ?)
            WHERE id = ?
            """,
            (st, prog, msg, res_json, err, now, now if st == "running" else None,
             now if st in ("done", "failed") else None, task_id),
        )
        return True


def get_comic_task(task_id: str) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        _recover_dead_owners(conn, task_id=task_id)
        row = conn.execute("SELECT * FROM comic_tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return None
    return _public_task(dict(row))


_SENSITIVE_TEXT = re.compile(
    r"\b(?:authorization|bearer|api[_ -]?key|api[_ -]?secret|password)\b|prompt|</?think\b"
    r"|提示词|密钥|(?:secret|token|signature)[\"'\s]*[:=]|\bsk-[a-z0-9_-]{6,}|data:[^\s;]+;base64,"
    r"|https?://[^\s]+[?][^\s]+", re.IGNORECASE,
)


def _safe_task_value(value):
    if isinstance(value, str):
        if "无法从 LLM 输出解析漫剧分镜 JSON 数组" in value:
            return "分镜模型未返回完整的 JSON 数组，请重试或更换项目分镜模型"
        if _SENSITIVE_TEXT.search(value):
            http_status = re.search(r"HTTP\s+\d{3}", value, re.IGNORECASE)
            return (http_status.group() + " · " if http_status else "") + "详细请求内容已隐藏"
    if isinstance(value, list):
        return [_safe_task_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe_task_value(item) for key, item in value.items()}
    return value


def _public_task(row: dict) -> dict:
    out: dict[str, Any] = {
        "task_id": row["id"],
        "episode_id": row["episode_id"],
        "depth": row["depth"],
        "status": row["status"],
        "progress": row["progress"],
        "message": row["message"],
        "error": row["error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at") or (row["updated_at"] if row["status"] in ("done", "failed") else None),
    }
    if row["result_json"]:
        try:
            out["result"] = json.loads(row["result_json"])
        except json.JSONDecodeError:
            out["result"] = None
    return _safe_task_value(scrub_public(out))


def comic_task_history(episode_id: int) -> list[dict]:
    with _conn() as conn:
        _recover_dead_owners(conn, episode_id=episode_id)
        rows = conn.execute("SELECT * FROM comic_tasks WHERE episode_id=? ORDER BY created_at DESC, rowid DESC",
                            (episode_id,)).fetchall()
    history = []
    prefix = f"/storage/exports/comic_episode_{episode_id}/versions/"
    for row in rows:
        task = _public_task(dict(row))
        result = task.get("result") or {}
        clips = result.get("clips") or {}
        compose = result.get("compose") or {}
        version = compose.get("version_url") if isinstance(compose, dict) else None
        url = None
        if task["status"] == "done" and isinstance(version, str) and version.startswith(prefix):
            name = version[len(prefix):]
            if re.fullmatch(r"[0-9a-f]{64}\.mp4", name):
                file = STORAGE_DIR / version.removeprefix("/storage/")
                if file.is_file() and not file.is_symlink() and file.stat().st_size > 0:
                    url = version
        items = []
        for item in (clips.get("items") or []) if isinstance(clips, dict) else []:
            if not isinstance(item, dict) or not isinstance(item.get("shot_number"), int):
                continue
            entry = {key: item[key] for key in ("shot_number", "status", "message", "attempts", "submissions",
                                                "retry_at", "wait_deadline") if key in item}
            entry["errors"] = [{k: err[k] for k in ("attempt", "error") if k in err}
                               for err in (item.get("errors") or []) if isinstance(err, dict)]
            items.append(entry)
        history.append({key: task[key] for key in ("task_id", "depth", "status", "progress", "message", "error",
                                                    "created_at", "started_at", "finished_at", "updated_at")})
        history[-1].update(version_url=url, items=items)
        planning = result.get("storyboard_progress")
        if isinstance(planning, dict):
            history[-1]["storyboard_progress"] = {key: planning[key] for key in
                ("completed_segments", "total_segments", "planned_shots", "model_requests", "repair_requests")
                if type(planning.get(key)) is int}
    return history
