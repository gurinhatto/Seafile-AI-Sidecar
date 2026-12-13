"""Clean up and Best of: photos the person may want to remove, and a year's best photos.

Nothing is deleted here. The app moves the photos it chooses into its recycle bin, so
every item is a normal media object (with repo_id and path). Encrypted libraries and
the apps' recycle bin (/.orangedrive-trash/) are never indexed, so they never appear.

Groups (best candidates first):
- duplicates   exact copies hidden from the timeline (dup_of); biggest first. Each item
               has duplicate_of, the copy that stays.
- blurry       sharpness below BLURRY_SHARPNESS (variance of the Laplacian on the 1024 px
               thumbnail); blurriest first.
- low_quality  the lowest aesthetic scores, bottom LOW_QUALITY_SHARE, never a favourite
               (the app sends its favourite ids), never already blurry or a screenshot.
- screenshots  is_screenshot; newest first.
"""

from __future__ import annotations

import base64
import math
import sqlite3
from typing import Any

from .stories.builder import Cand, _near_dup, candidates, score
from .timeline import VISIBLE, list_media, media_list

BLURRY_SHARPNESS = 40.0
LOW_QUALITY_SHARE = 0.05
LOW_QUALITY_MIN_SCORED = 20     # below this many scored photos "bottom 5%" means nothing
PREVIEW = 4
BEST_PER_DAY = 4

GROUPS = {
    "duplicates": "Duplicates",
    "blurry": "Blurry photos",
    "low_quality": "Low quality",
    "screenshots": "Screenshots",
}


def _ids(conn: sqlite3.Connection, sql: str, params: tuple) -> list[int]:
    return [r[0] for r in conn.execute(sql, params)]


def group_ids(conn: sqlite3.Connection, user_id: int, group: str, favourites: set[int] | None = None) -> list[int]:
    """The group's media ids, best candidates first."""
    if group == "duplicates":
        return _ids(conn, """SELECT m.id FROM media m JOIN media o ON o.id = m.dup_of AND o.status = 'indexed'
                             WHERE m.user_id = ? AND m.status = 'indexed' AND m.dup_of IS NOT NULL
                             ORDER BY m.size DESC, m.id""", (user_id,))
    if group == "blurry":
        return _ids(conn, f"""SELECT m.id FROM media m WHERE m.user_id = ? AND {VISIBLE} AND m.kind = 'photo'
                              AND m.is_screenshot = 0 AND m.sharpness IS NOT NULL AND m.sharpness < ?
                              ORDER BY m.sharpness, m.id""", (user_id, BLURRY_SHARPNESS))
    if group == "screenshots":
        return _ids(conn, f"""SELECT m.id FROM media m WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 1
                              ORDER BY m.taken_local DESC, m.id DESC""", (user_id,))
    if group == "low_quality":
        return _low_quality(conn, user_id, favourites or set())
    raise KeyError(group)


def _low_quality(conn: sqlite3.Connection, user_id: int, favourites: set[int]) -> list[int]:
    base = f"""FROM media m LEFT JOIN embeddings e ON e.media_id = m.id
               WHERE m.user_id = ? AND {VISIBLE} AND m.kind = 'photo' AND m.is_screenshot = 0
                 AND (m.sharpness IS NULL OR m.sharpness >= ?)"""
    # One scale only: the LAION predictor when it has run, else the CLIP "beautiful photo" score.
    laion = conn.execute(f"SELECT COUNT(*) {base} AND m.aesthetic IS NOT NULL", (user_id, BLURRY_SHARPNESS)).fetchone()[0]
    col = "m.aesthetic" if laion else "e.aesthetic"
    rows = conn.execute(f"SELECT m.id {base} AND {col} IS NOT NULL ORDER BY {col}, m.id",
                        (user_id, BLURRY_SHARPNESS)).fetchall()
    if len(rows) < LOW_QUALITY_MIN_SCORED:
        return []
    k = max(1, math.floor(len(rows) * LOW_QUALITY_SHARE))
    return [r[0] for r in rows[:k] if r[0] not in favourites]


def _items(conn: sqlite3.Connection, user_id: int, ids: list[int]) -> list[dict[str, Any]]:
    rows = list_media(conn, user_id, ids)
    items = media_list(conn, rows)
    for row, item in zip(rows, items):
        if row["dup_of"] is not None:
            item["duplicate_of"] = row["dup_of"]
    return items


def _subtitle(group: str, n: int, size: int) -> str:
    noun = {"duplicates": "extra cop" + ("y" if n == 1 else "ies"),
            "screenshots": "screenshot" + ("" if n == 1 else "s")}.get(group, "photo" + ("" if n == 1 else "s"))
    mb = size / 1e6
    return f"{n} {noun}" + (f" · {mb:.0f} MB" if mb >= 1 else "")


def overview(conn: sqlite3.Connection, user_id: int, favourites: set[int] | None = None) -> list[dict[str, Any]]:
    out = []
    for group, title in GROUPS.items():
        ids = group_ids(conn, user_id, group, favourites)
        if not ids:
            continue  # a group with nothing in it is left out
        size = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            size += conn.execute(f"SELECT COALESCE(SUM(size), 0) FROM media WHERE id IN ({','.join('?' * len(chunk))})",
                                 chunk).fetchone()[0]
        out.append({"id": group, "title": title, "subtitle": _subtitle(group, len(ids), size), "count": len(ids),
                    "bytes": size, "preview": _items(conn, user_id, ids[:PREVIEW])})
    return out


def _cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode().rstrip("=")


def _offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    if not raw.startswith("o:"):
        raise ValueError("bad cursor")
    n = int(raw[2:])
    if n < 0:
        raise ValueError("bad cursor")
    return n


def group_page(conn: sqlite3.Connection, user_id: int, group: str, cursor: str | None, limit: int,
               favourites: set[int] | None = None) -> dict[str, Any]:
    """One page of a group. KeyError for an unknown group, ValueError for a bad cursor."""
    ids = group_ids(conn, user_id, group, favourites)
    start = _offset(cursor)
    page = ids[start : start + limit]
    more = start + limit < len(ids)
    return {"items": _items(conn, user_id, page), "next_cursor": _cursor(start + limit) if more else None}


# -- Best of a year -------------------------------------------------------------------------


def years(conn: sqlite3.Connection, user_id: int) -> list[int]:
    return [int(r[0]) for r in conn.execute(
        f"""SELECT DISTINCT substr(m.taken_local, 1, 4) AS y FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.taken_local IS NOT NULL ORDER BY y DESC""", (user_id,))
        if r[0] and r[0].isdigit()]


def best(conn: sqlite3.Connection, user_id: int, year: int | None, limit: int) -> dict[str, Any]:
    """A year's best photos, ranked like the "Best of" story (aesthetic score, sharpness,
    exposure, faces). No screenshots, documents, receipts, duplicates, blurry photos or
    photos hidden from stories; at most BEST_PER_DAY a day and no near-identical shots."""
    ys = years(conn, user_id)
    year = year if year is not None else (ys[0] if ys else None)
    if year is None:
        return {"years": ys, "year": None, "items": []}
    cands = [c for c in candidates(conn, user_id, "substr(m.taken_local, 1, 4) = ? AND m.kind = 'photo'",
                                   (f"{year:04d}",))
             if c.sharpness >= BLURRY_SHARPNESS]
    for c in cands:
        c.score = score(c)
    chosen: list[Cand] = []
    per_day: dict[str, int] = {}
    for c in sorted(cands, key=lambda c: (-c.score, c.id)):
        if len(chosen) >= limit:
            break
        day = c.taken.date().isoformat()
        if per_day.get(day, 0) >= BEST_PER_DAY or any(_near_dup(c, k) for k in chosen):
            continue
        chosen.append(c)
        per_day[day] = per_day.get(day, 0) + 1
    rows = list_media(conn, user_id, [c.id for c in chosen])
    return {"years": ys, "year": year, "items": media_list(conn, rows)}
