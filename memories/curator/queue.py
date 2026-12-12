"""The curator's queue: what to ask the model, in what order.

Order (lower first):
  0  captions of the photos in today's and tomorrow's stories, and of a few photos
     of each person waiting for a name (the stories and album titles read them)
  1  story titles and slide captions
  2  album titles for people waiting for a name
  3  captions of every other photo, nicest photos first

plan() is cheap and idempotent: it is run at the start of each window and every hour.
A new LLM_MODEL_VERSION queues everything again; pending jobs of older versions are dropped.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

from ..config import Settings
from ..db import now, transaction
from ..stories.builder import story_basis
from ..timeline import VISIBLE

NAMING_MIN_PHOTOS = 5      # a person with this many photos is worth a name
PERSON_SAMPLE = 12         # photos captioned first for a person's album title
STORY_DAYS_AHEAD = 1


def _bump(conn: sqlite3.Connection, version: str, media_ids: list[int]) -> None:
    for i in range(0, len(media_ids), 500):
        chunk = [str(m) for m in media_ids[i : i + 500]]
        conn.execute(
            f"""UPDATE llm_jobs SET priority = 0 WHERE kind = 'caption' AND status = 'pending' AND model_version = ?
                AND target IN ({','.join('?' * len(chunk))})""",
            (version, *chunk),
        )


def _insert(conn: sqlite3.Connection, user_id: int, kind: str, target: str, version: str, priority: int) -> int:
    t = now()
    return conn.execute(
        """INSERT OR IGNORE INTO llm_jobs (user_id, kind, target, model_version, priority, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (user_id, kind, target, version, priority, t, t),
    ).rowcount


def plan(conn: sqlite3.Connection, settings: Settings, today: date | None = None) -> dict[str, int]:
    today = today or date.today()
    v = settings.llm_version
    stats = {"caption": 0, "story": 0, "person": 0}
    t = now()
    with transaction(conn):
        conn.execute("DELETE FROM llm_jobs WHERE status IN ('pending', 'error') AND model_version != ?", (v,))
        stats["caption"] = conn.execute(
            f"""INSERT OR IGNORE INTO llm_jobs (user_id, kind, target, model_version, priority, rank, created_at, updated_at)
                SELECT m.user_id, 'caption', CAST(m.id AS TEXT), ?, 3, -COALESCE(m.aesthetic, 5.0), ?, ?
                FROM media m
                WHERE {VISIBLE} AND m.kind = 'photo' AND m.thumb_key IS NOT NULL AND m.is_screenshot = 0
                  AND NOT EXISTS (SELECT 1 FROM media_caption c WHERE c.media_id = m.id AND c.model_version = ?)""",
            (v, t, t, v),
        ).rowcount

        days = [(today + timedelta(days=k)).isoformat() for k in range(STORY_DAYS_AHEAD + 1)]
        stories = conn.execute(
            f"SELECT * FROM stories WHERE hidden = 0 AND for_date IN ({','.join('?' * len(days))})", days
        ).fetchall()
        for r in stories:
            _bump(conn, v, [i["media_id"] for i in json.loads(r["items"])])
            basis = story_basis(r)
            done = conn.execute("SELECT 1 FROM story_ai WHERE story_id = ? AND basis = ? AND model_version = ?",
                                (r["id"], basis, v)).fetchone()
            if not done:
                stats["story"] += _insert(conn, r["user_id"], "story", f"{r['id']}:{basis}", v, 1)

        people = conn.execute(
            """SELECT p.id, p.user_id, COUNT(DISTINCT f.media_id) AS n FROM people p
               JOIN faces f ON f.person_id = p.id AND f.removed = 0
               WHERE p.name IS NULL AND p.hidden = 0 GROUP BY p.id HAVING n >= ?""",
            (NAMING_MIN_PHOTOS,),
        ).fetchall()
        for p in people:
            sample = [r[0] for r in conn.execute(
                """SELECT media_id FROM faces WHERE person_id = ? AND removed = 0
                   GROUP BY media_id ORDER BY MAX(w * h) DESC LIMIT ?""", (p["id"], PERSON_SAMPLE))]
            _bump(conn, v, sample)
            # The title is asked again when the album has grown a lot (5 -> 8 -> 16 -> 32 ... photos).
            stats["person"] += _insert(conn, p["user_id"], "person", f"{p['id']}:{int(p['n']).bit_length()}", v, 2)
        # Story titles of days gone by are no longer shown; keep a month for "Yesterday".
        conn.execute("DELETE FROM story_ai WHERE updated_at < ? AND story_id NOT IN (SELECT id FROM stories)",
                     (t - 30 * 86400,))
    return stats


def pick(conn: sqlite3.Connection, settings: Settings, n: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM llm_jobs WHERE status = 'pending' AND model_version = ?
           ORDER BY priority, rank, id LIMIT ?""",
        (settings.llm_version, n),
    ).fetchall()


def reset_running(conn: sqlite3.Connection) -> int:
    return conn.execute("UPDATE llm_jobs SET status = 'pending' WHERE status = 'running'").rowcount


def stats(conn: sqlite3.Connection, user_id: int | None = None) -> dict[str, int]:
    where, params = ("WHERE user_id = ?", (user_id,)) if user_id is not None else ("", ())
    rows = conn.execute(f"SELECT kind, status, COUNT(*) AS n FROM llm_jobs {where} GROUP BY kind, status", params)
    return {f"{r['kind']}_{r['status']}": r["n"] for r in rows}
