"""Phase 2 queries: timeline, On this day, years, months, days, places.

Every function takes user_id and filters on it. Visible items are indexed,
not exact duplicates of another item.
"""

from __future__ import annotations

import base64
import calendar
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

VISIBLE = "m.status = 'indexed' AND m.dup_of IS NULL"
BURST_SECONDS = 2
API = "/memories/v1"


def media_json(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "kind": r["kind"],
        "taken": r["taken_local"],
        "tz_offset": r["tz_offset"],
        "date_source": r["date_source"],
        "date_is_guess": r["date_source"] in ("filename", "mtime"),
        "width": r["width"],
        "height": r["height"],
        "duration": r["duration"],
        "place": r["place"],
        "lat": r["lat"],
        "lon": r["lon"],
        "camera": r["camera"],
        "repo_id": r["repo_id"],
        "path": r["path"],
        "size": r["size"],
        "is_screenshot": bool(r["is_screenshot"]),
        "thumb": f"{API}/media/{r['id']}/thumb?size=256",
        "preview": f"{API}/media/{r['id']}/thumb?size=1024",
        "original": f"{API}/media/{r['id']}/original",
    }


# -- cursor -------------------------------------------------------------------


def encode_cursor(taken: str, media_id: int) -> str:
    return base64.urlsafe_b64encode(f"{taken}|{media_id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, int]:
    pad = "=" * (-len(cursor) % 4)
    taken, _, mid = base64.urlsafe_b64decode(cursor + pad).decode().partition("|")
    datetime.fromisoformat(taken)  # validate
    return taken, int(mid)


def _ts(taken: str) -> float:
    return datetime.fromisoformat(taken).timestamp()


def collapse_bursts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """Photos within 2 seconds of each other become one stack; the sharpest is the cover."""
    out: list[dict[str, Any]] = []
    group: list[sqlite3.Row] = []

    def flush() -> None:
        if not group:
            return
        cover = max(group, key=lambda r: r["sharpness"] or 0) if len(group) > 1 else group[0]
        item = media_json(cover)
        if len(group) > 1:
            item["stack"] = {"count": len(group), "ids": [r["id"] for r in group]}
        out.append(item)

    for r in rows:
        if group and (
            r["kind"] != "photo"
            or group[-1]["kind"] != "photo"
            or abs(_ts(group[-1]["taken_local"]) - _ts(r["taken_local"])) > BURST_SECONDS
        ):
            flush()
            group = []
        group.append(r)
    flush()
    return out


def timeline(conn: sqlite3.Connection, user_id: int, cursor: str | None, limit: int) -> dict[str, Any]:
    params: dict[str, Any] = {"u": user_id, "lim": limit + 1}
    where = f"m.user_id = :u AND {VISIBLE}"
    if cursor:
        params["ct"], params["cid"] = decode_cursor(cursor)
        where += " AND (m.taken_local < :ct OR (m.taken_local = :ct AND m.id < :cid))"
    rows = conn.execute(
        f"SELECT m.* FROM media m WHERE {where} ORDER BY m.taken_local DESC, m.id DESC LIMIT :lim", params
    ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    # Do not split a burst across pages: pull in its remaining shots.
    if has_more and rows and rows[-1]["kind"] == "photo":
        last = rows[-1]
        extra = conn.execute(
            f"""SELECT m.* FROM media m WHERE m.user_id = :u AND {VISIBLE} AND m.kind = 'photo'
                AND (m.taken_local < :t OR (m.taken_local = :t AND m.id < :id)) AND m.taken_local >= :lo
                ORDER BY m.taken_local DESC, m.id DESC LIMIT 50""",
            {"u": user_id, "t": last["taken_local"], "id": last["id"],
             "lo": (datetime.fromisoformat(last["taken_local"]) - timedelta(seconds=BURST_SECONDS * 25)).isoformat()},
        ).fetchall()
        for r in extra:
            if _ts(rows[-1]["taken_local"]) - _ts(r["taken_local"]) > BURST_SECONDS:
                break
            rows.append(r)
        more = conn.execute(
            f"""SELECT 1 FROM media m WHERE m.user_id = :u AND {VISIBLE}
                AND (m.taken_local < :t OR (m.taken_local = :t AND m.id < :id)) LIMIT 1""",
            {"u": user_id, "t": rows[-1]["taken_local"], "id": rows[-1]["id"]},
        ).fetchone()
        has_more = more is not None

    days: list[dict[str, Any]] = []
    by_day: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_day.setdefault(r["taken_local"][:10], []).append(r)
    for day, items in by_day.items():
        days.append({"date": day, "items": collapse_bursts(items)})
    next_cursor = encode_cursor(rows[-1]["taken_local"], rows[-1]["id"]) if has_more and rows else None
    return {"days": days, "next_cursor": next_cursor}


# -- On this day --------------------------------------------------------------


def _mmdd_set(d: date, window: int) -> list[str]:
    out = []
    for delta in range(-window, window + 1):
        out.append((d + timedelta(days=delta)).strftime("%m-%d"))
    # 29 February is shown on 28 February in non-leap years.
    if d.month == 2 and d.day == 28 and not calendar.isleap(d.year) and "02-29" not in out:
        out.append("02-29")
    return out


def on_this_day_rows(
    conn: sqlite3.Connection, user_id: int, d: date, window: int = 0, exclude_hidden_in_stories: bool = False
) -> list[sqlite3.Row]:
    days = _mmdd_set(d, window)
    marks = ",".join("?" * len(days))
    extra = ""
    if exclude_hidden_in_stories:
        extra = "AND m.id NOT IN (SELECT media_id FROM story_hidden_media WHERE user_id = m.user_id)"
    return conn.execute(
        f"""SELECT m.* FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0
              AND substr(m.taken_local, 6, 5) IN ({marks})
              AND substr(m.taken_local, 1, 4) < ?
              {extra}
            ORDER BY m.taken_local DESC""",
        (user_id, *days, f"{d.year:04d}"),
    ).fetchall()


def on_this_day(conn: sqlite3.Connection, user_id: int, d: date) -> dict[str, Any]:
    rows = on_this_day_rows(conn, user_id, d, 0)
    window = 0
    if not rows:  # empty exact day: widen to plus or minus 3 days
        rows = on_this_day_rows(conn, user_id, d, 3)
        window = 3
    by_year: dict[int, list[sqlite3.Row]] = {}
    for r in rows:
        by_year.setdefault(int(r["taken_local"][:4]), []).append(r)
    # Skip a year with fewer than 3 photos, unless it is the only year with photos.
    if len(by_year) > 1:
        by_year = {y: v for y, v in by_year.items() if len(v) >= 3} or by_year
    years = [
        {"year": y, "years_ago": d.year - y, "items": collapse_bursts(v)}
        for y, v in sorted(by_year.items(), reverse=True)
    ]
    return {"date": d.isoformat(), "window_days": window, "years": years}


# -- groupings ------------------------------------------------------------------


def _grouped(conn: sqlite3.Connection, user_id: int, key_expr: str, where: str = "", params: tuple = ()) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        WITH g AS (
          SELECT m.id, {key_expr} AS k, m.taken_local,
                 ROW_NUMBER() OVER (PARTITION BY {key_expr}
                   ORDER BY m.is_screenshot, m.kind = 'video', COALESCE(m.sharpness, 0) DESC, m.id) AS rn,
                 COUNT(*) OVER (PARTITION BY {key_expr}) AS n,
                 MIN(m.taken_local) OVER (PARTITION BY {key_expr}) AS first_taken,
                 MAX(m.taken_local) OVER (PARTITION BY {key_expr}) AS last_taken
          FROM media m WHERE m.user_id = ? AND {VISIBLE} {where}
        )
        SELECT k, n, id AS cover, first_taken, last_taken FROM g WHERE rn = 1 AND k IS NOT NULL ORDER BY k DESC
        """,
        (user_id, *params),
    ).fetchall()
    return [
        {"key": r["k"], "count": r["n"], "cover": r["cover"],
         "cover_thumb": f"{API}/media/{r['cover']}/thumb?size=256",
         "first": r["first_taken"], "last": r["last_taken"]}
        for r in rows
    ]


def years(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    out = _grouped(conn, user_id, "substr(m.taken_local, 1, 4)")
    for g in out:
        g["year"] = int(g.pop("key"))
    return out


def months(conn: sqlite3.Connection, user_id: int, year: int) -> list[dict[str, Any]]:
    out = _grouped(conn, user_id, "substr(m.taken_local, 1, 7)", "AND substr(m.taken_local, 1, 4) = ?", (f"{year:04d}",))
    for g in out:
        g["month"] = g.pop("key")
    return out


def days(conn: sqlite3.Connection, user_id: int, month: str) -> list[dict[str, Any]]:
    out = _grouped(conn, user_id, "substr(m.taken_local, 1, 10)", "AND substr(m.taken_local, 1, 7) = ?", (month,))
    for g in out:
        g["date"] = g.pop("key")
    return out


def places(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    out = _grouped(conn, user_id, "m.place")
    for g in out:
        g["place"] = g.pop("key")
    out.sort(key=lambda g: g["count"], reverse=True)
    return out


def get_media(conn: sqlite3.Connection, user_id: int, media_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM media WHERE id = ? AND user_id = ?", (media_id, user_id)).fetchone()


def list_media(conn: sqlite3.Connection, user_id: int, ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT * FROM media WHERE user_id = ? AND id IN ({marks})", (user_id, *ids)).fetchall()
    by_id = {r["id"]: r for r in rows}
    return [by_id[i] for i in ids if i in by_id]
