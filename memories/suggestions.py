"""AI picks ("Picked for you"): a few cards per app view.

Rules first, embeddings second (Phase 3 step 5). Each card is
{id, title, subtitle, icon, media: [Media]} or {..., files: [File]}. Icons use the
names the app knows (lib/ui/widgets.dart iconByName). Picks are cached per user
and view for the day; the cache stores ids, and objects are rebuilt on read so
deleted files drop out. Encrypted libraries are never indexed, so Vault has no picks.
"""

from __future__ import annotations

import calendar
import json
import sqlite3
import time
from datetime import date, timedelta
from typing import Any, Callable

import numpy as np

from .config import get_settings
from .files import FILE_SELECT, file_json
from .stories import builder
from .timeline import TAG_MIN_SCORE, VISIBLE, media_by_ids

VIEWS = (
    "moments", "gallery", "albums", "map", "favourites",
    "files_home", "my_files", "shared", "offline",
    "type_video", "type_document", "type_other",
)
MAX_ITEMS = 40
MIN_MEDIA = 4
BIG_FILE = 50 * 1000 * 1000
MINE = "(r.kind IS NULL OR r.kind IN ('repo', 'mine'))"
SHARED = "r.kind IN ('srepo', 'grepo', 'shared', 'group')"

# (tag, title, icon) for gallery cards; the app's chips are Beach, Food, Family, Pets, Sunsets, Birthdays.
GALLERY_TAGS = [
    ("beach", "Beach days", "beach"),
    ("food", "Good eats", "food"),
    ("family", "Family time", "people"),
    ("sunset", "Golden hours", "sunset"),
    ("birthday", "Celebrations", "cake"),
    ("nature", "Out in nature", "nature"),
]


def _card(cid: str, title: str, subtitle: str, icon: str, media: list[int] | None = None,
          files: list[int] | None = None) -> dict[str, Any] | None:
    if media is not None:
        media = list(dict.fromkeys(media))[:MAX_ITEMS]
        if len(media) < MIN_MEDIA:
            return None
        return {"id": cid, "title": title, "subtitle": subtitle, "icon": icon, "media": media}
    files = list(dict.fromkeys(files or []))[:MAX_ITEMS]
    if not files:
        return None
    return {"id": cid, "title": title, "subtitle": subtitle, "icon": icon, "files": files}


def _photos(n: int) -> str:
    return "1 photo" if n == 1 else f"{n} photos"


def _files_sub(n: int) -> str:
    return "1 file" if n == 1 else f"{n} files"


def _best(conn: sqlite3.Connection, user_id: int, where: str, params: tuple = ()) -> list[int]:
    """Best photos for a selection: story rules (no screenshots, no near duplicates, scored)."""
    picked = builder.pick_best(builder.candidates(conn, user_id, where, params), n_min=MIN_MEDIA, n_max=MAX_ITEMS)
    return [c.id for c in sorted(picked, key=lambda c: -c.score)]


def _ids(conn: sqlite3.Connection, sql: str, params: tuple) -> list[int]:
    return [r[0] for r in conn.execute(sql, params)]


def _by_tag(conn: sqlite3.Connection, user_id: int, tag: str) -> list[int]:
    return _ids(conn, f"""SELECT m.id FROM media m JOIN tags t ON t.media_id = m.id
                          WHERE m.user_id = ? AND {VISIBLE} AND t.label = ? AND t.score >= ?
                          ORDER BY t.score * (1 + COALESCE(m.sharpness, 0) / 1000.0) DESC LIMIT ?""",
                (user_id, tag, TAG_MIN_SCORE, MAX_ITEMS))


# -- photo views ---------------------------------------------------------------------


def moments(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    cards = []
    last = today.year - 1
    ids = _best(conn, user_id, "substr(m.taken_local, 1, 4) = ?", (f"{last:04d}",))
    cards.append(_card(f"best-{last}", f"Best of {last}", f"{len(ids)} highlights", "star", ids))
    home = builder.compute_home(conn, user_id)
    if home:
        for t in sorted(builder.find_trips(conn, user_id, home), key=lambda t: t.end, reverse=True)[:2]:
            lo, hi = t.start.isoformat() + "T00:00:00", t.end.isoformat() + "T23:59:59"
            ids = _best(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi))
            cards.append(_card(f"trip-{t.start}", builder._trip_title(t), f"{(t.end - t.start).days + 1} days",
                               "place", ids))
    people = conn.execute(
        """SELECT p.id, p.name, COUNT(DISTINCT f.media_id) AS n FROM people p JOIN faces f ON f.person_id = p.id
           WHERE p.user_id = ? AND p.hidden = 0 AND f.removed = 0
           GROUP BY p.id HAVING n >= ? ORDER BY p.name IS NULL, n DESC LIMIT 2""",
        (user_id, MIN_MEDIA),
    ).fetchall()
    for p in people:
        ids = _best(conn, user_id, "m.id IN (SELECT media_id FROM faces WHERE person_id = ? AND removed = 0)", (p["id"],))
        title = f"With {p['name']}" if p["name"] else "Someone you see often"
        cards.append(_card(f"person-{p['id']}", title, _photos(p["n"]), "people", ids))
    pets = _by_tag(conn, user_id, "pets")
    cards.append(_card("pets", "Your pets", _photos(len(pets)), "pets", pets))
    return cards


def gallery(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    since = (today - timedelta(days=365)).isoformat()
    best = _best(conn, user_id, "m.taken_local >= ? AND m.kind = 'photo'", (since,))
    cards = [_card("best-recent", "Best shots this year", _photos(len(best)), "star", best)]
    videos = _ids(conn, f"""SELECT m.id FROM media m WHERE m.user_id = ? AND {VISIBLE} AND m.kind = 'video'
                            ORDER BY m.taken_local DESC LIMIT ?""", (user_id, MAX_ITEMS))
    cards.append(_card("videos", "Your videos", f"{len(videos)} videos", "videocam", videos))
    for tag, title, icon in GALLERY_TAGS:
        ids = _by_tag(conn, user_id, tag)
        cards.append(_card(f"tag-{tag}", title, _photos(len(ids)), icon, ids))
    return cards


def albums(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    """Suggested albums from place plus time: trips, then busy days in one place."""
    cards = []
    home = builder.compute_home(conn, user_id)
    if home:
        for t in sorted(builder.find_trips(conn, user_id, home), key=lambda t: t.end, reverse=True)[:3]:
            lo, hi = t.start.isoformat() + "T00:00:00", t.end.isoformat() + "T23:59:59"
            ids = _best(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi))
            cards.append(_card(f"album-trip-{t.start}", builder._trip_title(t), "Create an album", "place", ids))
    busy = conn.execute(
        f"""SELECT substr(m.taken_local, 1, 10) AS d, m.place, COUNT(*) AS n FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.place IS NOT NULL
            GROUP BY d, m.place HAVING n >= 15 ORDER BY d DESC LIMIT 3""",
        (user_id,),
    ).fetchall()
    for b in busy:
        d = date.fromisoformat(b["d"])
        ids = _best(conn, user_id, "substr(m.taken_local, 1, 10) = ? AND m.place = ?", (b["d"], b["place"]))
        title = f"{b['place'].split(',')[0]}, {d.day} {calendar.month_name[d.month]} {d.year}"
        cards.append(_card(f"album-day-{b['d']}", title, "Create an album", "event", ids))
    return cards


def map_view(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    cards = []
    rows = conn.execute(
        f"""SELECT m.place, COUNT(*) AS n FROM media m WHERE m.user_id = ? AND {VISIBLE} AND m.place IS NOT NULL
            GROUP BY m.place ORDER BY n DESC LIMIT 3""",
        (user_id,),
    ).fetchall()
    for r in rows:
        ids = _best(conn, user_id, "m.place = ?", (r["place"],))
        cards.append(_card(f"place-{r['place']}", r["place"].split(",")[0], _photos(r["n"]), "place", ids))
    return cards


def favourites(conn: sqlite3.Connection, user_id: int, today: date, favs: list[int]) -> list:
    """Nearest embeddings to the user's favourites; without them, the best-rated photos."""
    from .ai.search import shared_index

    version = get_settings().clip_model_version
    if favs:
        idx = shared_index._load(conn, user_id, version)
        if len(idx.ids):
            pos = {int(m): i for i, m in enumerate(idx.ids)}
            fav_rows = [pos[f] for f in favs if f in pos]
            if fav_rows:
                centroid = idx.mat[fav_rows].astype(np.float32).mean(axis=0)
                centroid /= max(float(np.linalg.norm(centroid)), 1e-12)
                sims = idx.mat.astype(np.float32) @ centroid
                exclude = set(favs)
                order = [int(idx.ids[i]) for i in np.argsort(-sims) if int(idx.ids[i]) not in exclude]
                visible = set(_ids(conn, f"SELECT m.id FROM media m WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0",
                                   (user_id,)))
                ids = [i for i in order if i in visible][:MAX_ITEMS]
                return [_card("similar-favs", "Similar to your favourites", "Picked by the AI", "favorite", ids)]
    ids = _ids(conn, f"""SELECT m.id FROM media m LEFT JOIN embeddings e ON e.media_id = m.id
                         WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0 AND m.kind = 'photo'
                         ORDER BY COALESCE(e.aesthetic, 0) DESC, COALESCE(m.sharpness, 0) DESC LIMIT ?""",
               (user_id, MAX_ITEMS * 3))
    ids = [i for i in ids if i not in set(favs)]
    return [_card("love-these", "You might love these", "Top rated by the AI", "favorite", ids)]


# -- file views ------------------------------------------------------------------------


def _file_ids(conn: sqlite3.Connection, user_id: int, where: str, order: str, params: tuple = (), limit: int = 20) -> list[int]:
    return _ids(conn, f"""SELECT f.id FROM files f LEFT JOIN repos r ON r.user_id = f.user_id AND r.repo_id = f.repo_id
                          WHERE f.user_id = ? AND {where} ORDER BY {order} LIMIT ?""", (user_id, *params, limit))


def files_home(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    now = int(time.time())
    recent = _file_ids(conn, user_id, "f.mtime >= ?", "f.mtime DESC", (now - 30 * 86400,), 8)
    big = _file_ids(conn, user_id, "f.size > ?", "f.size DESC", (BIG_FILE,))
    year_ago = now - 365 * 86400
    last_year = _file_ids(conn, user_id, "f.mtime BETWEEN ? AND ?", "f.mtime DESC", (year_ago - 45 * 86400, year_ago + 45 * 86400))
    return [
        _card("f-left", "Continue where you left off", _files_sub(len(recent)), "history", files=recent),
        _card("f-big", "Large files to review", _files_sub(len(big)), "storage", files=big),
        _card("f-lastyear", "From this time last year", _files_sub(len(last_year)), "event", files=last_year),
    ]


def my_files(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    now = int(time.time())
    old = _file_ids(conn, user_id, f"{MINE} AND f.mtime < ?", "f.size DESC", (now - 365 * 86400,))
    docs = _file_ids(conn, user_id, f"{MINE} AND f.type_group = 'document'", "f.mtime DESC", (), 10)
    return [
        _card("f-old", "Not changed in over a year", _files_sub(len(old)), "history", files=old),
        _card("f-docs", "Documents you worked on lately", _files_sub(len(docs)), "description", files=docs),
    ]


def shared(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    now = int(time.time())
    week = _file_ids(conn, user_id, f"{SHARED} AND f.mtime >= ?", "f.mtime DESC", (now - 7 * 86400,))
    if week:
        return [_card("f-shared-week", "Shared this week", _files_sub(len(week)), "people", files=week)]
    month = _file_ids(conn, user_id, f"{SHARED} AND f.mtime >= ?", "f.mtime DESC", (now - 30 * 86400,))
    return [_card("f-shared", "Changed in shared libraries", _files_sub(len(month)), "people", files=month)]


def offline(conn: sqlite3.Connection, user_id: int, today: date) -> list:
    docs = _file_ids(conn, user_id, "f.type_group = 'document' AND f.sub_type IN ('pdf', 'word', 'excel', 'powerpoint')",
                     "f.mtime DESC", (), 8)
    return [_card("f-offline", "Worth keeping offline", _files_sub(len(docs)), "cloud_done", files=docs)]


def by_type(type_group: str) -> Callable[[sqlite3.Connection, int, date], list]:
    def pick(conn: sqlite3.Connection, user_id: int, today: date) -> list:
        newest = _file_ids(conn, user_id, "f.type_group = ?", "f.mtime DESC", (type_group,), 8)
        biggest = _file_ids(conn, user_id, "f.type_group = ?", "f.size DESC", (type_group,), 8)
        return [
            _card(f"t-new-{type_group}", "Recently added", _files_sub(len(newest)), "new_releases", files=newest),
            _card(f"t-big-{type_group}", "Biggest files", _files_sub(len(biggest)), "storage", files=biggest),
        ]
    return pick


BUILDERS: dict[str, Callable[[sqlite3.Connection, int, date], list]] = {
    "moments": moments, "gallery": gallery, "albums": albums, "map": map_view,
    "files_home": files_home, "my_files": my_files, "shared": shared, "offline": offline,
    "type_video": by_type("video"), "type_document": by_type("document"), "type_other": by_type("other"),
}


# -- cache and hydration ------------------------------------------------------------------


def compute(conn: sqlite3.Connection, user_id: int, view: str, today: date, favs: list[int] | None = None) -> list[dict]:
    if view == "favourites":
        cards = favourites(conn, user_id, today, favs or [])
    else:
        cards = BUILDERS[view](conn, user_id, today)
    return [c for c in cards if c]


def get(conn: sqlite3.Connection, user_id: int, view: str, favs: list[int] | None = None,
        refresh: bool = False, today: date | None = None) -> list[dict[str, Any]]:
    today = today or date.today()
    if view == "favourites" and favs:
        cards = compute(conn, user_id, view, today, favs)  # depends on the app's list: not cached
    else:
        row = conn.execute("SELECT day, payload FROM suggestion_cache WHERE user_id = ? AND view = ?",
                           (user_id, view)).fetchone()
        if row and row["day"] == today.isoformat() and not refresh:
            cards = json.loads(row["payload"])
        else:
            cards = compute(conn, user_id, view, today)
            conn.execute(
                """INSERT INTO suggestion_cache (user_id, view, day, payload) VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id, view) DO UPDATE SET day = excluded.day, payload = excluded.payload""",
                (user_id, view, today.isoformat(), json.dumps(cards)),
            )
    return hydrate(conn, user_id, cards)


def hydrate(conn: sqlite3.Connection, user_id: int, cards: list[dict]) -> list[dict[str, Any]]:
    out = []
    for c in cards:
        card = {k: c[k] for k in ("id", "title", "subtitle", "icon")}
        if "media" in c:
            card["media"] = media_by_ids(conn, user_id, c["media"])
            if not card["media"]:
                continue
        else:
            ids = c["files"]
            rows = conn.execute(f"{FILE_SELECT} WHERE f.user_id = ? AND f.id IN ({','.join('?' * len(ids))})",
                                (user_id, *ids)).fetchall()
            by_id = {r["id"]: file_json(r) for r in rows}
            card["files"] = [by_id[i] for i in ids if i in by_id]
            if not card["files"]:
                continue
        out.append(card)
    return out


def warm(conn: sqlite3.Connection, user_id: int, today: date | None = None) -> None:
    """Nightly: precompute every view so the app opens instantly."""
    for view in BUILDERS:
        get(conn, user_id, view, refresh=True, today=today)
