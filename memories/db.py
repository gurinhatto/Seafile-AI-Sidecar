"""SQLite access. One connection per request or per worker loop, WAL mode.

The schema lives in Alembic migrations (migrations/versions). Runtime code uses
plain sqlite3 with named parameters; every query that touches user data filters
on user_id.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import get_settings

ROOT = Path(__file__).resolve().parent.parent


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or get_settings().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def migrate(path: Path | None = None) -> None:
    """Bring the database to the latest Alembic revision."""
    from alembic import command
    from alembic.config import Config

    import fcntl

    path = path or get_settings().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    # The api and worker containers share the database: only one migrates at a time,
    # the other waits and then finds nothing left to do.
    with open(path.parent / ".migrate.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            command.upgrade(cfg, "head")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    # WAL is a property of the file; set it once here as well.
    conn = connect(path)
    conn.close()


def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def kv_history(conn: sqlite3.Connection, key: str) -> list:
    """A short list kept in kv (newest last), e.g. the worker's last hour for the admin page."""
    try:
        value = json.loads(kv_get(conn, key) or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def kv_push(conn: sqlite3.Connection, key: str, entry: dict, keep: int) -> None:
    kv_set(conn, key, json.dumps((kv_history(conn, key) + [entry])[-keep:]))


def now() -> int:
    return int(time.time())
