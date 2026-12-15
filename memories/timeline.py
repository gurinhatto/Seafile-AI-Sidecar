"""Phase 2 queries: timeline, On this day, years, months, days, places, albums.

Every function takes user_id and filters on it. Visible items are indexed,
not exact duplicates of another item. JSON shapes follow the app's contract
(Seafile-Photo-Apps docs/API_CONTRACT.md).
"""

from __future__ import annotations

import base64
import calendar
import sqlite3
import statistics
from datetime import date, datetime, timedelta
from typing import Any

VISIBLE = "m.status = 'indexed' AND m.dup_of IS NULL"
BURST_SECONDS = 2
API = "/memories/v1"
TAG_MIN_SCORE = 0.5        # a tag counts for albums, filters, search and the app's tag list
ALBUM_MIN_PHOTOS = 5       # smallest "Things" album


# -- media objects ---------------------------------------------------------------


def media_json(r: sqlite3.Row, tags: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": r["id"],
        "name": r["path"].rsplit("/", 1)[-1],
        "kind": r["kind"],
        "taken_local": r["taken_local"],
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
        "tags": tags or [],
        "repo_id": r["repo_id"],
        "path": r["path"],
        "size": r["size"],
        "is_screenshot": bool(r["is_screenshot"]),
        "thumb": f"{API}/media/{r['id']}/thumb?size=256",
        "preview": f"{API}/media/{r['id']}/thumb?size=1024",
        "original": f"{API}/media/{r['id']}/original",
    }


def tags_for(conn: sqlite3.Connection, ids: list[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in conn.execute(
            f"""SELECT media_id, label FROM tags WHERE media_id IN ({','.join('?' * len(chunk))})
                AND score >= ? ORDER BY score DESC""",
            (*chunk, TAG_MIN_SCORE),
        ):
            out.setdefault(r["media_id"], []).append(r["label"])
    return out


def media_list(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    tags = tags_for(conn, [r["id"] for r in rows])
    return [media_json(r, tags.get(r["id"])) for r in rows]


def media_by_ids(conn: sqlite3.Connection, user_id: int, ids: list[int]) -> list[dict[str, Any]]:
    """Media objects in the order of ids; ids of other users or hidden items are dropped."""
    rows = [r for r in list_media(conn, user_id, ids) if r["status"] == "indexed"]
    return media_list(conn, rows)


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


def collapse_bursts(rows: list[sqlite3.Row], tags: dict[int, list[str]] | None = None) -> list[dict[str, Any]]:
    """Photos within 2 seconds of each other become one stack; the sharpest is the cover."""
    tags = tags or {}
    out: list[dict[str, Any]] = []
    group: list[sqlite3.Row] = []

    def flush() -> None:
        if not group:
            return
        cover = max(group, key=lambda r: r["sharpness"] or 0) if len(group) > 1 else group[0]
        item = media_json(cover, tags.get(cover["id"]))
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

    tags = tags_for(conn, [r["id"] for r in rows])
    by_day: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_day.setdefault(r["taken_local"][:10], []).append(r)
    days = [{"date": day, "items": collapse_bursts(items, tags)} for day, items in by_day.items()]
    next_cursor = encode_cursor(rows[-1]["taken_local"], rows[-1]["id"]) if has_more and rows else None
    # `items` is the flat list the app reads; `days` is the same items grouped by day.
    return {"items": [i for d in days for i in d["items"]], "days": days, "next_cursor": next_cursor}


# -- On this day --------------------------------------------------------------


def _mmdd_set(d: date, window: int) -> list[str]:
    out = []
    for delta in range(-window, window + 1):
        out.append((d + timedelta(days=delta)).strftime("%m-%d"))
    # 29 February is shown on 28 February in non-leap years.
    if d.month == 2 and d.day == 28 and not calendar.isleap(d.year) and "02-29" not in out:
        out.append("02-29")
    return out


def on_this_day_rows(conn: sqlite3.Connection, user_id: int, d: date, window: int = 0) -> list[sqlite3.Row]:
    days = _mmdd_set(d, window)
    marks = ",".join("?" * len(days))
    return conn.execute(
        f"""SELECT m.* FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0
              AND substr(m.taken_local, 6, 5) IN ({marks})
              AND substr(m.taken_local, 1, 4) < ?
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
    tags = tags_for(conn, [r["id"] for r in rows])
    # Contract: {"years": {"2025": [Media], ...}}, newest year first.
    years = {str(y): collapse_bursts(v, tags) for y, v in sorted(by_year.items(), reverse=True)}
    return {"date": d.isoformat(), "window_days": window, "years": years, "months": _months_ago(conn, user_id, d)}


MONTHS_BACK = 11  # 12 months back is the same date a year ago: that is in "years"
MONTH_MIN_PHOTOS = 3


def months_back(d: date, k: int) -> date | None:
    """The same day of the month k months earlier; None when that month has no such day (31st, 29 Feb)."""
    y, m = d.year, d.month - k
    while m <= 0:
        m, y = m + 12, y - 1
    try:
        return date(y, m, d.day)
    except ValueError:
        return None


def _months_ago(conn: sqlite3.Connection, user_id: int, d: date) -> dict[str, list[dict[str, Any]]]:
    """{"2026-11": [Media], ...}: photos taken on this day of the month in each of the last 11
    months, newest first; months with fewer than 3 photos are left out."""
    out: dict[str, list[dict[str, Any]]] = {}
    for k in range(1, MONTHS_BACK + 1):
        day = months_back(d, k)
        if day is None:
            continue
        rows = conn.execute(
            f"""SELECT m.* FROM media m WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0
                AND substr(m.taken_local, 1, 10) = ? ORDER BY m.taken_local DESC""",
            (user_id, day.isoformat()),
        ).fetchall()
        if len(rows) >= MONTH_MIN_PHOTOS:
            out[day.isoformat()[:7]] = collapse_bursts(rows, tags_for(conn, [r["id"] for r in rows]))
    return out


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


def _covers(conn: sqlite3.Connection, user_id: int, groups: list[dict[str, Any]]) -> None:
    """Replace the cover id with a full media object (the app expects one)."""
    media = {m["id"]: m for m in media_by_ids(conn, user_id, [g["cover"] for g in groups])}
    for g in groups:
        g["cover_id"] = g["cover"]
        g["cover"] = media.get(g["cover"])


# -- places (Map view) ------------------------------------------------------------

PLACE_KEY = "COALESCE(m.place, printf('%.1f, %.1f', m.lat, m.lon))"


def places(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    """Places with name, lat, lon, count and a cover photo.

    Grouped by nearest city (GeoNames). Photos with GPS but no city (GeoNames not
    installed, or far from any town) are grouped by coordinates rounded to 0.1 degree.
    """
    rows = conn.execute(
        f"""SELECT {PLACE_KEY} AS k, m.lat, m.lon FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.lat IS NOT NULL AND m.lon IS NOT NULL""",
        (user_id,),
    ).fetchall()
    coords: dict[str, tuple[list[float], list[float]]] = {}
    for r in rows:
        la, lo = coords.setdefault(r["k"], ([], []))
        la.append(r["lat"])
        lo.append(r["lon"])
    groups = _grouped(conn, user_id, PLACE_KEY, "AND m.lat IS NOT NULL AND m.lon IS NOT NULL")
    out = []
    for g in groups:
        la, lo = coords.get(g["key"], ([], []))
        if not la:
            continue
        out.append({
            "id": f"place:{g['key']}", "name": g["key"],
            "lat": round(statistics.median(la), 4), "lon": round(statistics.median(lo), 4),
            "count": g["count"], "cover": g["cover"], "first": g["first"], "last": g["last"],
        })
    out.sort(key=lambda p: p["count"], reverse=True)
    _covers(conn, user_id, out)
    return out


# -- automatic albums ---------------------------------------------------------------


def _subtitle(n: int) -> str:
    return "1 photo" if n == 1 else f"{n} photos"


def albums(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    """People, Places, Things (tags, Phase 3) and Years. Ids: person:N, place:X, tag:x, year:N.

    A person's album is titled with their name; until they have one, with the curator's
    suggestion, and "ask_name" tells the app to ask who they are."""
    out: list[dict[str, Any]] = []
    people = conn.execute(
        f"""SELECT p.id, p.name, p.album_title, p.naming_skipped, COUNT(DISTINCT m.id) AS n,
                   (SELECT media_id FROM faces WHERE id = p.cover_face_id) AS cover
            FROM people p JOIN faces f ON f.person_id = p.id AND f.removed = 0
            JOIN media m ON m.id = f.media_id AND {VISIBLE}
            WHERE p.user_id = ? AND p.hidden = 0
            GROUP BY p.id HAVING n >= ? ORDER BY p.name IS NULL, n DESC""",
        (user_id, ALBUM_MIN_PHOTOS),
    ).fetchall()
    for p in people:
        out.append({"id": f"person:{p['id']}", "title": p["name"] or p["album_title"] or "Who is this?",
                    "subtitle": _subtitle(p["n"]), "group": "People", "count": p["n"], "cover": p["cover"],
                    "person_id": p["id"], "ask_name": p["name"] is None and not p["naming_skipped"]})
    for g in sorted(_grouped(conn, user_id, "m.place"), key=lambda g: g["key"]):
        out.append({"id": f"place:{g['key']}", "title": g["key"].split(",")[0], "subtitle": _subtitle(g["count"]),
                    "group": "Places", "count": g["count"], "cover": g["cover"]})
    tag_rows = conn.execute(
        f"""SELECT t.label, COUNT(*) AS n, MAX(m.id) AS any_id FROM tags t JOIN media m ON m.id = t.media_id
            WHERE m.user_id = ? AND {VISIBLE} AND t.score >= ?
            GROUP BY t.label HAVING n >= ? ORDER BY t.label""",
        (user_id, TAG_MIN_SCORE, ALBUM_MIN_PHOTOS),
    ).fetchall()
    for r in tag_rows:
        cover = conn.execute(
            f"""SELECT m.id FROM media m JOIN tags t ON t.media_id = m.id
                WHERE m.user_id = ? AND {VISIBLE} AND t.label = ? AND t.score >= ?
                ORDER BY t.score * (1 + COALESCE(m.sharpness, 0) / 1000.0) DESC LIMIT 1""",
            (user_id, r["label"], TAG_MIN_SCORE),
        ).fetchone()["id"]
        out.append({"id": f"tag:{r['label']}", "title": r["label"].capitalize(), "subtitle": _subtitle(r["n"]),
                    "group": "Things", "count": r["n"], "cover": cover})
    for g in years(conn, user_id):
        out.append({"id": f"year:{g['year']}", "title": str(g["year"]), "subtitle": _subtitle(g["count"]),
                    "group": "Years", "count": g["count"], "cover": g["cover"]})
    _covers(conn, user_id, out)
    return out


def album_items(conn: sqlite3.Connection, user_id: int, album_id: str, cursor: str | None, limit: int) -> dict[str, Any] | None:
    kind, _, key = album_id.partition(":")
    params: dict[str, Any] = {"u": user_id, "k": key, "lim": limit + 1, "min": TAG_MIN_SCORE}
    if kind == "place":
        cond = f"{PLACE_KEY} = :k"
    elif kind == "tag":
        cond = "m.id IN (SELECT media_id FROM tags WHERE label = :k AND score >= :min)"
    elif kind == "year":
        cond = "substr(m.taken_local, 1, 4) = :k"
    elif kind == "person" and key.isdigit():
        from .ai.people import resolve  # an old id (merged or re-clustered away) shows where it went

        params["k"] = resolve(conn, user_id, int(key)) or int(key)
        cond = """m.id IN (SELECT f.media_id FROM faces f JOIN people p ON p.id = f.person_id
                   WHERE f.person_id = :k AND f.removed = 0 AND p.user_id = :u)"""
    else:
        return None
    where = f"m.user_id = :u AND {VISIBLE} AND {cond}"
    if cursor:
        params["ct"], params["cid"] = decode_cursor(cursor)
        where += " AND (m.taken_local < :ct OR (m.taken_local = :ct AND m.id < :cid))"
    rows = conn.execute(
        f"SELECT m.* FROM media m WHERE {where} ORDER BY m.taken_local DESC, m.id DESC LIMIT :lim", params
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "id": album_id,
        "items": media_list(conn, rows),
        "next_cursor": encode_cursor(rows[-1]["taken_local"], rows[-1]["id"]) if more and rows else None,
    }


# -- lookups -------------------------------------------------------------------------


def get_media(conn: sqlite3.Connection, user_id: int, media_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM media WHERE id = ? AND user_id = ?", (media_id, user_id)).fetchone()


def list_media(conn: sqlite3.Connection, user_id: int, ids: list[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    by_id: dict[int, sqlite3.Row] = {}
    uniq = list(dict.fromkeys(ids))
    for i in range(0, len(uniq), 500):
        chunk = uniq[i : i + 500]
        for r in conn.execute(
            f"SELECT * FROM media WHERE user_id = ? AND id IN ({','.join('?' * len(chunk))})", (user_id, *chunk)
        ):
            by_id[r["id"]] = r
    return [by_id[i] for i in uniq if i in by_id]
