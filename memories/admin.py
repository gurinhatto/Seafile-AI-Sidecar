"""What the admin page shows: the board, the worker, the curator, the model server and the API.

Everything is read from the database (the worker and the curator write their state and a
short history there), from /proc, from the model server and from the API's own counters.
Read only: nothing here changes any state. No file names, search words or tokens.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .curator import guard
from .db import kv_get, kv_history, now
from .ops import disk

ERRORS_SHOWN = 15
RENDERS_SHOWN = 10


# -- the board ---------------------------------------------------------------------------


def _loadavg() -> list[float] | None:
    try:
        return [float(x) for x in Path("/proc/loadavg").read_text().split()[:3]]
    except (OSError, ValueError):
        return None


def _mem_total_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _uptime_seconds() -> int | None:
    try:
        return int(float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def system(settings: Settings, seafile_ok: bool | None) -> dict[str, Any]:
    disks = {}
    for label, path in (("data", settings.data_dir), ("cache", settings.cache_dir), ("backups", settings.backup_dir),
                        ("import", settings.import_dir)):
        try:
            disks[label] = disk(path)
        except OSError:
            disks[label] = None
    return {
        "cpu_percent": guard.cpu_percent(sample=0.5),
        "cores": os.cpu_count(),
        "load": _loadavg(),
        "memory_total_mb": _mem_total_mb(),
        "memory_available_mb": guard.mem_available_mb(),
        "temperature_c": guard.max_temp_c(),
        "uptime_seconds": _uptime_seconds(),
        "disks": disks,
        "seafile_reachable": seafile_ok,
        "disk_alert_percent": settings.disk_alert_percent,
    }


# -- the worker ---------------------------------------------------------------------------


def worker(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    beat = kv_get(conn, "worker_heartbeat")
    queue: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT stage, status, COUNT(*) AS n FROM jobs GROUP BY stage, status"):
        queue.setdefault(r["stage"], {})[r["status"]] = r["n"]
    media = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM media GROUP BY status")}
    docs = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM file_text GROUP BY status")}
    errors = [dict(r) for r in conn.execute(
        """SELECT stage, media_id, attempts, error, updated_at FROM jobs
           WHERE status = 'error' ORDER BY updated_at DESC LIMIT ?""", (ERRORS_SHOWN,))]
    renders = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM story_renders GROUP BY status")}
    recent_renders = [dict(r) for r in conn.execute(
        """SELECT story_id, user_id, status, music, error, requested_at, updated_at FROM story_renders
           ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, updated_at DESC
           LIMIT ?""", (RENDERS_SHOWN,))]
    last_crawl = kv_get(conn, "last_crawl")
    from .music.catalog import summary

    return {
        "last_seen_seconds": now() - int(beat) if beat else None,
        "media": media,
        "queue": queue,
        "documents": docs,
        "crawl_requests": conn.execute("SELECT COUNT(*) FROM crawl_requests").fetchone()[0],
        "last_crawl": int(last_crawl) if last_crawl else None,
        "crawl_every_seconds": settings.crawl_interval_seconds,
        "nightly_last": kv_get(conn, "nightly_date"),
        "nightly_hour": settings.nightly_hour,
        "minutes": kv_history(conn, "worker_minutes"),
        "errors": errors,
        "renders": renders,
        "recent_renders": recent_renders,
        "music": summary(settings.music_dir),
    }


# -- the curator --------------------------------------------------------------------------


def curator(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    raw = kv_get(conn, "curator_state")
    state = json.loads(raw) if raw else None
    queue: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT kind, status, COUNT(*) AS n FROM llm_jobs GROUP BY kind, status"):
        queue.setdefault(r["kind"], {})[r["status"]] = r["n"]
    from .admin_actions import curator_batch
    from .curator.service import describe_job

    running = [{"job": describe_job(r), "kind": r["kind"], "seconds": now() - r["updated_at"], "attempts": r["attempts"]}
               for r in conn.execute("SELECT * FROM llm_jobs WHERE status = 'running' ORDER BY updated_at")]
    recent = kv_history(conn, "curator_recent")
    # How long a job takes lately, per kind (successful jobs only), and what that means for the queue.
    pace: dict[str, dict[str, Any]] = {}
    for kind in {e.get("kind") for e in recent if e.get("ok")}:
        secs = [e["seconds"] for e in recent if e.get("kind") == kind and e.get("ok")]
        avg = sum(secs) / len(secs)
        pending = queue.get(kind, {}).get("pending", 0)
        pace[kind] = {"avg_seconds": round(avg, 1), "jobs": len(secs), "pending": pending,
                      "work_seconds_left": round(avg * pending)}
    errors = [dict(r) | {"job": describe_job(r)} for r in conn.execute(
        """SELECT kind, target, attempts, error, updated_at FROM llm_jobs
           WHERE status = 'error' ORDER BY updated_at DESC LIMIT ?""", (ERRORS_SHOWN,))]
    day_ago = now() - 86400
    from .curator.service import paused

    return {
        "enabled": bool(settings.llm_url),
        "paused": paused(conn),
        "state": state,
        "state_age_seconds": now() - state["at"] if state and state.get("at") else None,
        "model": settings.llm_model,
        "window": settings.llm_window,
        "idle_mode": settings.llm_idle,
        "queue": queue,
        "running": running,
        "done_last_24h": conn.execute("SELECT COUNT(*) FROM llm_jobs WHERE status = 'done' AND updated_at >= ?",
                                      (day_ago,)).fetchone()[0],
        "recent": recent[::-1],
        "batch": curator_batch(conn),
        "pace": pace,
        "errors": errors,
    }


# -- the model server ---------------------------------------------------------------------


def llm(settings: Settings, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """Ollama's own view: version, models in memory and installed. Works with any
    OpenAI-compatible server too, with less detail."""
    if not settings.llm_url:
        return {"configured": False}
    from .curator import llm as llm_mod

    transport = transport or llm_mod._transport
    out: dict[str, Any] = {"configured": True, "url": settings.llm_url, "reachable": False}
    started = time.monotonic()
    try:
        with httpx.Client(base_url=settings.llm_url, timeout=3.0, transport=transport) as http:
            r = http.get("/api/version")
            out["reachable"] = True
            out["ms"] = round(1000 * (time.monotonic() - started))
            if r.status_code != 200:
                out["ollama"] = False
                return out
            out["ollama"] = True
            out["version"] = r.json().get("version")
            ps = http.get("/api/ps").json().get("models") or []
            out["loaded"] = [{"name": m.get("name"), "size": m.get("size"), "size_vram": m.get("size_vram"),
                              "expires_at": m.get("expires_at"), "context": m.get("context_length")} for m in ps]
            tags = http.get("/api/tags").json().get("models") or []
            out["installed"] = [{"name": m.get("name"), "size": m.get("size"),
                                 "modified_at": m.get("modified_at")} for m in tags]
    except (httpx.HTTPError, ValueError) as e:
        out["error"] = type(e).__name__ if not str(e) else str(e)[:200]
    return out


# -- users ----------------------------------------------------------------------------------


def users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) | {"needs_login": bool(r["needs_login"])} for r in conn.execute(
        """SELECT u.id, u.email, u.needs_login, u.last_seen,
                  (SELECT COUNT(*) FROM media m WHERE m.user_id = u.id AND m.status != 'missing') AS media,
                  (SELECT COUNT(*) FROM media m WHERE m.user_id = u.id AND m.status = 'new') AS to_index,
                  (SELECT COUNT(*) FROM repos r WHERE r.user_id = u.id) AS libraries
           FROM users u ORDER BY u.id""")]


def report(conn: sqlite3.Connection, settings: Settings, seafile_ok: bool | None, api: dict[str, Any]) -> dict[str, Any]:
    return {
        "at": now(),
        "system": system(settings, seafile_ok),
        "worker": worker(conn, settings),
        "curator": curator(conn, settings),
        "llm": llm(settings),
        "api": api,
        "users": users(conn),
    }
