"""SQLite job history storage."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "web.db"


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                app_id TEXT NOT NULL,
                status TEXT NOT NULL,
                command TEXT NOT NULL,
                log_path TEXT NOT NULL,
                exit_code INTEGER,
                summary TEXT NOT NULL DEFAULT '',
                started_at TEXT,
                finished_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_started ON jobs(status, started_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_app_started ON jobs(app_id, started_at)")


def create_job(job_id: str, app_id: str, command: str, log_path: str, status: str = "waiting") -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(_connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO jobs (id, app_id, status, command, log_path, started_at)
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (job_id, app_id, status, command, log_path),
        )


def update_job(job_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"status", "command", "log_path", "exit_code", "summary", "started_at", "finished_at"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不允许更新任务字段: {', '.join(sorted(unknown))}")
    keys = list(fields.keys())
    sql = "UPDATE jobs SET " + ", ".join(f"{k} = ?" for k in keys) + " WHERE id = ?"
    params = list(fields.values()) + [job_id]
    with closing(_connect()) as conn, conn:
        conn.execute(sql, params)


def get_job(job_id: str) -> dict[str, Any] | None:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_jobs(app_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    sql = "SELECT * FROM jobs"
    params: list[Any] = []
    if app_id:
        sql += " WHERE app_id = ?"
        params.append(app_id)
    sql += " ORDER BY COALESCE(finished_at, started_at, '') DESC LIMIT ?"
    params.append(limit)
    with closing(_connect()) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def active_count() -> int:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('waiting', 'running')").fetchone()
    return int(row[0] or 0)


def running_count() -> int:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'running'").fetchone()
    return int(row[0] or 0)
