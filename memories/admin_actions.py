"""The admin page's management side: lists with filters, and the actions on them.

Queues (worker AI jobs, curator jobs, story videos), photos with what every model found,
the stories of the coming days, and maintenance tasks the worker carries out.

Content (photo thumbnails, file names, captions, text in photos, stories) is shown for the
admin's own account only, unless ADMIN_CONTENT_ALL=1. Queues, counts and ids cover every user.
Every action is logged with the admin's user id.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
from datetime import date, timedelta
from pathlib import PurePosixPath
from typing import Any

from .config import Settings
from .db import kv_get, kv_set, now, transaction

log = logging.getLogger("memories.admin")

MAX_IDS = 1000
PAGE_MAX = 200
WORKER_STATUSES = ("pending", "running", "done", "error", "skipped")
CURATOR_PRIORITIES = {-1: "first", 0: "coming stories", 1: "story titles", 2: "album titles", 3: "other photos"}
TASK_KINDS = ("crawl", "stories", "recluster", "backup", "music")


class Denied(Exception):
    """The admin may not see this user's content."""


class NotFound(Exception):
    pass


class Invalid(ValueError):
    pass


# -- whose content --------------------------------------------------------------------------


def content_users(settings: Settings, admin_id: int) -> set[int] | None:
    """Users whose photos the admin may see: None means everyone."""
    return None if settings.admin_content_all else {admin_id}


def may_see(allowed: set[int] | None, user_id: int) -> bool:
    return allowed is None or user_id in allowed


def _name(allowed: set[int] | None, user_id: int, path: str | None) -> str | None:
    return PurePosixPath(path).name if path and may_see(allowed, user_id) else None


def _thumb(allowed: set[int] | None, user_id: int, media_id: int, has_thumb: bool) -> str | None:
    return f"/memories/v1/admin/media/{media_id}/thumb" if has_thumb and may_see(allowed, user_id) else None


def _ids(ids: list[int]) -> list[int]:
    ids = sorted({int(i) for i in ids})
    if not ids:
        raise Invalid("select at least one item")
    if len(ids) > MAX_IDS:
        raise Invalid(f"at most {MAX_IDS} items at a time")
    return ids


def _marks(ids: list) -> str:
    return ",".join("?" * len(ids))


def _page(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(PAGE_MAX, limit)), max(0, offset)


# -- worker AI jobs ---------------------------------------------------------------------------


def worker_jobs(conn: sqlite3.Connection, allowed: set[int] | None, status: str = "pending", stage: str | None = None,
                user_id: int | None = None, media_id: int | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    where, params = ["1 = 1"], []
    if status and status != "all":
        where.append("j.status = ?")
        params.append(status)
    if stage:
        where.append("j.stage = ?")
        params.append(stage)
    if user_id:
        where.append("m.user_id = ?")
        params.append(user_id)
    if media_id:
        where.append("j.media_id = ?")
        params.append(media_id)
    cond = " AND ".join(where)
    # Pending jobs in the order the worker takes them; the rest newest first.
    order = "j.priority, j.id" if status == "pending" else "j.updated_at DESC, j.id DESC"
    total = conn.execute(f"SELECT COUNT(*) FROM jobs j JOIN media m ON m.id = j.media_id WHERE {cond}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT j.*, m.user_id, m.path, m.thumb_key FROM jobs j JOIN media m ON m.id = j.media_id
            WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
    stages = [r[0] for r in conn.execute("SELECT DISTINCT stage FROM jobs ORDER BY stage")]
    return {"total": total, "offset": offset, "stages": stages, "items": [{
        "id": r["id"], "position": offset + k + 1 if status == "pending" else None,
        "media_id": r["media_id"], "user_id": r["user_id"], "stage": r["stage"], "status": r["status"],
        "priority": r["priority"], "attempts": r["attempts"], "error": r["error"], "model_version": r["model_version"],
        "created_at": r["created_at"], "updated_at": r["updated_at"],
        "name": _name(allowed, r["user_id"], r["path"]), "thumb": _thumb(allowed, r["user_id"], r["media_id"], bool(r["thumb_key"])),
    } for k, r in enumerate(rows)]}


def worker_job_action(conn: sqlite3.Connection, action: str, ids: list[int], admin_id: int) -> int:
    """retry (run again), top (next to run, even while the Pi is busy), bottom (with the backfill),
    skip (never run). Running jobs are never touched."""
    ids = _ids(ids)
    t = now()
    sql = {
        "retry": "UPDATE jobs SET status = 'pending', attempts = 0, error = NULL, updated_at = ? "
                 "WHERE status IN ('error', 'skipped', 'done') AND id IN ({})",
        "top": "UPDATE jobs SET status = 'pending', priority = -1, attempts = CASE WHEN status = 'pending' THEN attempts ELSE 0 END, "
               "error = NULL, updated_at = ? WHERE status IN ('pending', 'error', 'skipped') AND id IN ({})",
        "bottom": "UPDATE jobs SET priority = 1, updated_at = ? WHERE status = 'pending' AND id IN ({})",
        "skip": "UPDATE jobs SET status = 'skipped', updated_at = ? WHERE status IN ('pending', 'error') AND id IN ({})",
    }.get(action)
    if sql is None:
        raise Invalid(f"unknown action {action}")
    n = conn.execute(sql.format(_marks(ids)), (t, *ids)).rowcount
    log.info("admin (user %s): %s on %d of %d worker jobs", admin_id, action, n, len(ids))
    return n


# -- curator jobs ---------------------------------------------------------------------------------


def _describe(kind: str, target: str) -> str:
    from .curator.service import describe_job

    return describe_job({"kind": kind, "target": target})


def curator_jobs(conn: sqlite3.Connection, settings: Settings, allowed: set[int] | None, status: str = "pending",
                 kind: str | None = None, user_id: int | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    where, params = ["1 = 1"], []
    if status and status != "all":
        where.append("l.status = ?")
        params.append(status)
    if kind:
        where.append("l.kind = ?")
        params.append(kind)
    if user_id:
        where.append("l.user_id = ?")
        params.append(user_id)
    cond = " AND ".join(where)
    order = "l.priority, l.rank, l.id" if status == "pending" else "l.updated_at DESC, l.id DESC"
    total = conn.execute(f"SELECT COUNT(*) FROM llm_jobs l WHERE {cond}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT l.*, m.path, m.thumb_key FROM llm_jobs l
            LEFT JOIN media m ON l.kind = 'caption' AND m.id = CAST(l.target AS INTEGER)
            WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
    batch = json.loads(kv_get(conn, "curator_batch") or "{}")
    in_batch = set(batch.get("ids") or [])
    return {"total": total, "offset": offset, "priorities": CURATOR_PRIORITIES, "model_version": settings.llm_version,
            "batch": batch, "items": [{
                "id": r["id"], "position": offset + k + 1 if status == "pending" else None,
                "kind": r["kind"], "job": _describe(r["kind"], r["target"]), "target": r["target"], "user_id": r["user_id"],
                "status": r["status"], "priority": r["priority"], "priority_name": CURATOR_PRIORITIES.get(r["priority"], str(r["priority"])),
                "attempts": r["attempts"], "error": r["error"], "model_version": r["model_version"],
                "old_model": r["model_version"] != settings.llm_version, "in_batch": r["id"] in in_batch,
                "updated_at": r["updated_at"], "created_at": r["created_at"],
                "media_id": int(r["target"]) if r["kind"] == "caption" and r["target"].isdigit() else None,
                "name": _name(allowed, r["user_id"], r["path"]),
                "thumb": _thumb(allowed, r["user_id"], int(r["target"]), bool(r["thumb_key"]))
                if r["kind"] == "caption" and r["target"].isdigit() else None,
            } for k, r in enumerate(rows)]}


def curator_batch(conn: sqlite3.Connection) -> dict[str, Any]:
    """The batch the curator picked last: each job and where it stands."""
    batch = json.loads(kv_get(conn, "curator_batch") or "{}")
    ids = batch.get("ids") or []
    rows = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM llm_jobs WHERE id IN ({_marks(ids)})", ids)} if ids else {}
    t = now()
    return {"at": batch.get("at"), "mode": batch.get("mode"), "jobs": [{
        "id": i, "job": _describe(rows[i]["kind"], rows[i]["target"]), "kind": rows[i]["kind"], "status": rows[i]["status"],
        "running_seconds": t - rows[i]["updated_at"] if rows[i]["status"] == "running" else None,
        "error": rows[i]["error"],
    } if i in rows else {"id": i, "job": "removed", "status": "gone"} for i in ids]}


def curator_job_action(conn: sqlite3.Connection, action: str, ids: list[int], admin_id: int,
                       priority: int | None = None) -> int:
    """retry, top (first in line), bottom (last in line), priority (0-3), skip. Running jobs are never touched.
    A change applies from the curator's next batch."""
    ids = _ids(ids)
    t = now()
    if action == "priority":
        if priority not in (0, 1, 2, 3):
            raise Invalid("priority must be 0, 1, 2 or 3")
        sql, params = ("UPDATE llm_jobs SET priority = ?, updated_at = ? WHERE status = 'pending' AND id IN ({})",
                       (priority, t))
    else:
        sql = {
            "retry": "UPDATE llm_jobs SET status = 'pending', attempts = 0, error = NULL, updated_at = ? "
                     "WHERE status IN ('error', 'skipped', 'done') AND id IN ({})",
            "top": "UPDATE llm_jobs SET status = 'pending', priority = -1, error = NULL, "
                   "attempts = CASE WHEN status = 'pending' THEN attempts ELSE 0 END, updated_at = ? "
                   "WHERE status IN ('pending', 'error', 'skipped') AND id IN ({})",
            "bottom": "UPDATE llm_jobs SET priority = 3, rank = 1e9, updated_at = ? WHERE status = 'pending' AND id IN ({})",
            "skip": "UPDATE llm_jobs SET status = 'skipped', updated_at = ? WHERE status IN ('pending', 'error') AND id IN ({})",
        }.get(action)
        params = (t,)
        if sql is None:
            raise Invalid(f"unknown action {action}")
    n = conn.execute(sql.format(_marks(ids)), (*params, *ids)).rowcount
    log.info("admin (user %s): %s on %d of %d curator jobs", admin_id, action, n, len(ids))
    return n


def pause_curator(conn: sqlite3.Connection, admin_id: int, hours: float | None = None) -> dict[str, Any]:
    """Pause the curator (and unload its model), for some hours or until resumed."""
    from .curator.service import PAUSE_KEY

    if hours is not None and not (0 < hours <= 24 * 30):
        raise Invalid("hours must be between 0 and 720")
    t = now()
    p = {"at": t, "by": admin_id, "until": t + int(hours * 3600) if hours else None}
    kv_set(conn, PAUSE_KEY, json.dumps(p))
    log.info("admin (user %s): paused the curator%s", admin_id, f" for {hours:g} h" if hours else "")
    return p


def resume_curator(conn: sqlite3.Connection, admin_id: int) -> None:
    from .curator.service import PAUSE_KEY

    conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KEY,))
    log.info("admin (user %s): resumed the curator", admin_id)


def plan_now(conn: sqlite3.Connection, admin_id: int) -> None:
    kv_set(conn, "curator_plan_now", str(now()))
    log.info("admin (user %s): asked the curator to plan its work now", admin_id)


# -- story videos ----------------------------------------------------------------------------------


def renders(conn: sqlite3.Connection, allowed: set[int] | None, status: str | None = None,
            limit: int = 50, offset: int = 0) -> dict[str, Any]:
    from .stories.render import queued_ahead

    limit, offset = _page(limit, offset)
    where, params = ("WHERE r.status = ?", [status]) if status and status != "all" else ("", [])
    total = conn.execute(f"SELECT COUNT(*) FROM story_renders r {where}", params).fetchone()[0]
    rows = conn.execute(
        f"""SELECT r.*, s.title, s.type, s.for_date FROM story_renders r LEFT JOIN stories s ON s.id = r.story_id {where}
            ORDER BY CASE r.status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, r.requested_at DESC
            LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
    return {"total": total, "offset": offset, "items": [{
        "story_id": r["story_id"], "user_id": r["user_id"], "status": r["status"], "music": r["music"], "error": r["error"],
        "requested_at": r["requested_at"], "updated_at": r["updated_at"],
        "queued": queued_ahead(conn, r["story_id"]) if r["status"] == "pending" else None,
        "title": r["title"] if may_see(allowed, r["user_id"]) else None, "type": r["type"], "for_date": r["for_date"],
    } for r in rows]}


def render_action(conn: sqlite3.Connection, action: str, story_ids: list[str], admin_id: int) -> int:
    """retry (a failed video), cancel (a waiting or failed request; a running one finishes)."""
    ids = sorted({str(s) for s in story_ids})
    if not ids or len(ids) > MAX_IDS:
        raise Invalid("select between 1 and 1000 videos")
    if action == "retry":
        n = conn.execute(f"UPDATE story_renders SET status = 'pending', error = NULL, requested_at = ?, updated_at = ? "
                         f"WHERE status = 'error' AND story_id IN ({_marks(ids)})", (now(), now(), *ids)).rowcount
    elif action == "cancel":
        n = conn.execute(f"DELETE FROM story_renders WHERE status IN ('pending', 'error') AND story_id IN ({_marks(ids)})",
                         ids).rowcount
    else:
        raise Invalid(f"unknown action {action}")
    log.info("admin (user %s): %s on %d of %d story videos", admin_id, action, n, len(ids))
    return n


# -- photos and what the models found ----------------------------------------------------------------

HAS = {
    "caption": "EXISTS (SELECT 1 FROM media_caption c WHERE c.media_id = m.id)",
    "tags": "EXISTS (SELECT 1 FROM tags t WHERE t.media_id = m.id)",
    "faces": "EXISTS (SELECT 1 FROM faces f WHERE f.media_id = m.id AND f.removed = 0)",
    "text": "EXISTS (SELECT 1 FROM media_text x WHERE x.media_id = m.id AND x.text != '')",
    "failed": "EXISTS (SELECT 1 FROM jobs j WHERE j.media_id = m.id AND j.status = 'error')",
}


def media_list(conn: sqlite3.Connection, allowed: set[int] | None, user_id: int | None = None, has: str | None = None,
               q: str | None = None, limit: int = 48, offset: int = 0) -> dict[str, Any]:
    limit, offset = _page(limit, offset)
    where, params = ["m.status = 'indexed'"], []
    if allowed is not None:
        where.append(f"m.user_id IN ({_marks(list(allowed))})")
        params += list(allowed)
    if user_id:
        where.append("m.user_id = ?")
        params.append(user_id)
    if has:
        if has not in HAS:
            raise Invalid(f"has must be one of {', '.join(HAS)}")
        where.append(HAS[has])
    if q:
        if q.strip().isdigit():
            where.append("m.id = ?")
            params.append(int(q))
        else:
            where.append("m.path LIKE ? ESCAPE '\\'")
            params.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    cond = " AND ".join(where)
    order = ("(SELECT c.updated_at FROM media_caption c WHERE c.media_id = m.id) DESC, m.id DESC" if has == "caption"
             else "COALESCE(m.indexed_at, 0) DESC, m.id DESC")
    total = conn.execute(f"SELECT COUNT(*) FROM media m WHERE {cond}", params).fetchone()[0]
    rows = conn.execute(f"SELECT m.* FROM media m WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?",
                        (*params, limit, offset)).fetchall()
    ids = [r["id"] for r in rows]
    captions, tags, people = {}, {}, {}
    if ids:
        marks = _marks(ids)
        captions = {r[0]: r[1] for r in conn.execute(
            f"SELECT media_id, caption FROM media_caption WHERE media_id IN ({marks})", ids)}
        for r in conn.execute(f"SELECT media_id, label FROM tags WHERE media_id IN ({marks}) AND score >= 0.5 "
                              f"ORDER BY score DESC", ids):
            tags.setdefault(r[0], []).append(r[1])
        for r in conn.execute(f"""SELECT f.media_id, COALESCE(p.name, 'person ' || p.id) FROM faces f
                                  JOIN people p ON p.id = f.person_id WHERE f.media_id IN ({marks}) AND f.removed = 0""", ids):
            people.setdefault(r[0], []).append(r[1])
    return {"total": total, "offset": offset, "items": [{
        "id": r["id"], "user_id": r["user_id"], "name": PurePosixPath(r["path"]).name, "kind": r["kind"],
        "taken": r["taken_local"], "place": r["place"], "aesthetic": r["aesthetic"],
        "caption": captions.get(r["id"]), "tags": tags.get(r["id"], [])[:4], "people": people.get(r["id"], []),
        "thumb": f"/memories/v1/admin/media/{r['id']}/thumb" if r["thumb_key"] else None,
    } for r in rows]}


def _own_media(conn: sqlite3.Connection, allowed: set[int] | None, media_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
    if row is None:
        raise NotFound("no such photo")
    if not may_see(allowed, row["user_id"]):
        raise Denied("this photo belongs to another user (ADMIN_CONTENT_ALL is off)")
    return row


def media_detail(conn: sqlite3.Connection, settings: Settings, allowed: set[int] | None, media_id: int) -> dict[str, Any]:
    m = _own_media(conn, allowed, media_id)
    repo = conn.execute("SELECT name FROM repos WHERE repo_id = ? AND user_id = ?", (m["repo_id"], m["user_id"])).fetchone()
    cap = conn.execute("SELECT * FROM media_caption WHERE media_id = ?", (media_id,)).fetchone()
    text = conn.execute("SELECT * FROM media_text WHERE media_id = ?", (media_id,)).fetchone()
    return {
        "id": m["id"], "user_id": m["user_id"], "library": repo["name"] if repo else None, "path": m["path"],
        "kind": m["kind"], "status": m["status"], "size": m["size"], "width": m["width"], "height": m["height"],
        "duration": m["duration"], "taken": m["taken_local"], "date_source": m["date_source"], "camera": m["camera"],
        "place": m["place"], "lat": m["lat"], "lon": m["lon"],
        "scores": {"aesthetic": m["aesthetic"], "sharpness": m["sharpness"], "brightness": m["brightness"],
                   "screenshot": bool(m["is_screenshot"]), "duplicate_of": m["dup_of"]},
        "thumb": f"/memories/v1/admin/media/{m['id']}/thumb?size=1024" if m["thumb_key"] else None,
        "tags": [dict(r) for r in conn.execute("SELECT label, score FROM tags WHERE media_id = ? ORDER BY score DESC", (media_id,))],
        "faces": [{"id": r["id"], "box": [r["x"], r["y"], r["w"], r["h"]], "score": r["det_score"],
                   "person_id": r["person_id"], "person": r["pname"], "source": r["assign_source"], "model_version": r["model_version"]}
                  for r in conn.execute("""SELECT f.*, p.name AS pname FROM faces f LEFT JOIN people p ON p.id = f.person_id
                                           WHERE f.media_id = ? AND f.removed = 0""", (media_id,))],
        "text": {"text": text["text"], "model_version": text["model_version"]} if text else None,
        "caption": {"caption": cap["caption"], "tags": json.loads(cap["tags"]), "rejected": json.loads(cap["rejected"]),
                    "model_version": cap["model_version"], "updated_at": cap["updated_at"]} if cap else None,
        "jobs": [dict(r) for r in conn.execute(
            "SELECT id, stage, status, priority, attempts, error, model_version, updated_at FROM jobs WHERE media_id = ? ORDER BY stage",
            (media_id,))],
        "curator_jobs": [dict(r) for r in conn.execute(
            "SELECT id, status, priority, attempts, error, model_version, updated_at FROM llm_jobs WHERE kind = 'caption' AND target = ?",
            (str(media_id),))],
        "model_version": settings.llm_version,
    }


def media_thumb(conn: sqlite3.Connection, settings: Settings, allowed: set[int] | None, media_id: int, size: int):
    from .indexer.thumbs import thumb_path

    m = _own_media(conn, allowed, media_id)
    if not m["thumb_key"]:
        raise NotFound("no thumbnail yet")
    path = thumb_path(settings.thumbs_dir, m["thumb_key"], 1024 if size > 256 else 256)
    if not path.is_file():
        raise NotFound("thumbnail file missing")
    return path


def media_redo(conn: sqlite3.Connection, settings: Settings, allowed: set[int] | None, media_id: int,
               stages: list[str], caption: bool, admin_id: int) -> dict[str, int]:
    """Run models again on one photo, first in line. Faces again forgets the people fixes of this photo."""
    m = _own_media(conn, allowed, media_id)
    t = now()
    out = {"jobs": 0, "caption": 0}
    with transaction(conn):
        if stages:
            out["jobs"] = conn.execute(
                f"""UPDATE jobs SET status = 'pending', priority = -1, attempts = 0, error = NULL, updated_at = ?
                    WHERE media_id = ? AND status != 'running' AND stage IN ({_marks(stages)})""",
                (t, media_id, *stages)).rowcount
        if caption:
            out["caption"] = conn.execute(
                """INSERT INTO llm_jobs (user_id, kind, target, model_version, priority, status, created_at, updated_at)
                   VALUES (?, 'caption', ?, ?, -1, 'pending', ?, ?)
                   ON CONFLICT(kind, target, model_version) DO UPDATE SET status = 'pending', priority = -1,
                     attempts = 0, error = NULL, updated_at = excluded.updated_at
                   WHERE llm_jobs.status != 'running'""",
                (m["user_id"], str(media_id), settings.llm_version, t, t)).rowcount
    log.info("admin (user %s): photo %s again: %s%s", admin_id, media_id, ", ".join(stages) or "no AI steps",
             " and a new caption" if caption else "")
    return out


# -- stories of the coming days ----------------------------------------------------------------------


def stories(conn: sqlite3.Connection, settings: Settings, allowed: set[int] | None, start: date, days: int,
            user_id: int | None = None) -> dict[str, Any]:
    from .stories.builder import ai_text, story_basis, story_json

    days = max(1, min(14, days))
    dates = [(start + timedelta(days=k)).isoformat() for k in range(days)]
    where, params = [f"s.for_date IN ({_marks(dates)})"], list(dates)
    if allowed is not None:
        where.append(f"s.user_id IN ({_marks(list(allowed))})")
        params += list(allowed)
    if user_id:
        where.append("s.user_id = ?")
        params.append(user_id)
    rows = conn.execute(f"SELECT s.* FROM stories s WHERE {' AND '.join(where)} ORDER BY s.for_date, s.user_id, s.score DESC",
                        params).fetchall()
    out = []
    for r in rows:
        j = story_json(conn, r)
        basis = story_basis(r)
        job = conn.execute("SELECT status, priority, error FROM llm_jobs WHERE kind = 'story' AND target = ? AND model_version = ?",
                           (f"{r['id']}:{basis}", settings.llm_version)).fetchone()
        render = conn.execute("SELECT status FROM story_renders WHERE story_id = ?", (r["id"],)).fetchone()
        out.append({
            "id": r["id"], "user_id": r["user_id"], "date": r["for_date"], "type": r["type"], "hidden": bool(r["hidden"]),
            "score": round(r["score"], 2), "title": j["title"], "subtitle": j["subtitle"], "built_title": r["title"],
            "ai_title": ai_text(conn, r) is not None, "title_job": dict(job) if job else None,
            "video": render["status"] if render else None,
            "items": [{"media_id": i["media_id"], "caption": i["caption"], "duration": i["duration"],
                       "thumb": f"/memories/v1/admin/media/{i['media_id']}/thumb"} for i in j["items"]],
        })
    return {"dates": dates, "stories": out}


def story_action(conn: sqlite3.Connection, settings: Settings, allowed: set[int] | None, story_id: str,
                 action: str, admin_id: int) -> None:
    from .stories.builder import story_basis

    r = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if r is None:
        raise NotFound("no such story")
    if not may_see(allowed, r["user_id"]):
        raise Denied("this story belongs to another user (ADMIN_CONTENT_ALL is off)")
    if action in ("hide", "unhide"):
        conn.execute("UPDATE stories SET hidden = ? WHERE id = ?", (int(action == "hide"), story_id))
    elif action == "title":
        t = now()
        conn.execute(
            """INSERT INTO llm_jobs (user_id, kind, target, model_version, priority, status, created_at, updated_at)
               VALUES (?, 'story', ?, ?, -1, 'pending', ?, ?)
               ON CONFLICT(kind, target, model_version) DO UPDATE SET status = 'pending', priority = -1,
                 attempts = 0, error = NULL, updated_at = excluded.updated_at WHERE llm_jobs.status != 'running'""",
            (r["user_id"], f"{story_id}:{story_basis(r)}", settings.llm_version, t, t))
    else:
        raise Invalid(f"unknown action {action}")
    log.info("admin (user %s): %s story %s", admin_id, action, story_id)


# -- maintenance tasks -----------------------------------------------------------------------------------


def tasks(conn: sqlite3.Connection, limit: int = 30) -> list[dict[str, Any]]:
    return [dict(r) | {"args": json.loads(r["args"] or "{}")} for r in conn.execute(
        "SELECT * FROM admin_tasks ORDER BY id DESC LIMIT ?", (max(1, min(200, limit)),))]


def add_task(conn: sqlite3.Connection, kind: str, user_id: int | None, args: dict[str, Any], admin_id: int) -> int:
    if kind not in TASK_KINDS:
        raise Invalid(f"kind must be one of {', '.join(TASK_KINDS)}")
    if user_id is not None and not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
        raise NotFound("no such user")
    clean = {"days": max(1, min(14, int(args.get("days", 2))))} if kind == "stories" else {}
    same = conn.execute("SELECT id FROM admin_tasks WHERE status = 'pending' AND kind = ? AND user_id IS ? AND args = ?",
                        (kind, user_id, json.dumps(clean))).fetchone()
    if same:  # asked twice: once is enough
        return same["id"]
    tid = conn.execute("INSERT INTO admin_tasks (kind, user_id, args, requested_by, requested_at) VALUES (?, ?, ?, ?, ?)",
                       (kind, user_id, json.dumps(clean), admin_id, now())).lastrowid
    log.info("admin (user %s): asked for %s%s", admin_id, kind, f" for user {user_id}" if user_id else "")
    return tid


# -- settings, as the service sees them ----------------------------------------------------------------

def _secret(name: str) -> bool:
    return "secret" in name or name.endswith("_key") or "password" in name or "webhook" in name


def settings_view(settings: Settings) -> list[dict[str, Any]]:
    out = []
    for f in dataclasses.fields(settings):
        value = getattr(settings, f.name)
        if _secret(f.name):
            value = "(set)" if value else "(not set)"
        elif isinstance(value, frozenset):
            value = sorted(value)
        elif not isinstance(value, (int, float, bool, str, type(None), list)):
            value = str(value)
        out.append({"name": f.name, "env": f.name.upper(), "value": value})
    return out
