"""Phase 6: health, backups and alerts."""

from __future__ import annotations

import glob
import logging
import shutil
import sqlite3
import time
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .db import connect, kv_get, kv_set, now

log = logging.getLogger(__name__)


def cpu_temperature() -> float | None:
    temps = []
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            temps.append(int(Path(p).read_text().strip()) / 1000.0)
        except (OSError, ValueError):
            pass
    return max(temps) if temps else None


def disk(path: Path) -> dict[str, float]:
    path.mkdir(parents=True, exist_ok=True)
    u = shutil.disk_usage(path)
    return {
        "free_gb": round(u.free / 1e9, 2),
        "used_percent": round(100.0 * (u.total - u.free) / u.total, 1) if u.total else 0.0,
    }


def health(conn: sqlite3.Connection, settings: Settings, seafile_ok: bool) -> dict[str, Any]:
    from .ai.jobs import queue_stats

    try:
        conn.execute("SELECT 1").fetchone()
        db_ok = True
    except sqlite3.Error:
        db_ok = False
    queue = queue_stats(conn) if db_ok else {}
    heartbeat = kv_get(conn, "worker_heartbeat") if db_ok else None
    worker_age = now() - int(heartbeat) if heartbeat else None
    d = disk(settings.data_dir)
    status = "ok"
    if not db_ok or not seafile_ok:
        status = "degraded"
    if worker_age is None or worker_age > 300 or d["used_percent"] > settings.disk_alert_percent:
        status = "degraded"
    return {
        "status": status,
        "database": db_ok,
        "seafile_reachable": seafile_ok,
        "worker_last_seen_seconds": worker_age,
        "queue": queue,
        "users_needing_login": conn.execute("SELECT COUNT(*) FROM users WHERE needs_login = 1").fetchone()[0] if db_ok else None,
        "disk": d,
        "cpu_temperature_c": cpu_temperature(),
    }


def backup(settings: Settings) -> Path:
    """Online SQLite backup (same as `sqlite3 memories.db ".backup ..."`), then prune old ones."""
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    dest = settings.backup_dir / f"memories-{date.today().isoformat()}.db"
    src = connect(settings.db_path)
    out = sqlite3.connect(dest)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    cutoff = time.time() - settings.backup_keep_days * 86400
    for old in settings.backup_dir.glob("memories-*.db"):
        if old.stat().st_mtime < cutoff:
            old.unlink()
    log.info("backup written to %s", dest)
    return dest


def check_alerts(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    """Disk over the limit or a stuck queue. Sends at most one alert per problem per 6 hours."""
    problems = []
    d = disk(settings.data_dir)
    if d["used_percent"] > settings.disk_alert_percent:
        problems.append(f"disk {d['used_percent']}% used ({d['free_gb']} GB free)")
    stuck = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status = 'running' AND updated_at < ?", (now() - 3600,)
    ).fetchone()[0]
    if stuck:
        problems.append(f"{stuck} AI jobs running for over an hour")
    errors = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'error'").fetchone()[0]
    if errors > 100:
        problems.append(f"{errors} AI jobs failed")
    for p in problems:
        key = "alert:" + p.split()[0]
        last = kv_get(conn, key)
        if last and now() - int(last) < 6 * 3600:
            continue
        kv_set(conn, key, str(now()))
        log.error("ALERT: %s", p)
        if settings.alert_webhook_url:
            try:
                httpx.post(settings.alert_webhook_url, json={"text": f"Memories service: {p}"}, timeout=10)
            except httpx.HTTPError as e:
                log.warning("alert webhook failed: %s", type(e).__name__)
    return problems
