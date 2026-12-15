"""Phase 4: find stories for a date and pick their best photos.

A story is data; the app plays it. Story ids are stable (derived from what the
story is about, not from the day it is shown), so a dismissed story stays
dismissed when it would show again on a later day.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import math
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np

from ..ai.aesthetic import normalized as aesthetic_norm
from ..ai.tags import HIDE_FROM_STORIES
from ..db import now, transaction
from ..indexer.geo import haversine_km
from ..indexer.thumbs import hamming
from ..timeline import TAG_MIN_SCORE, VISIBLE

log = logging.getLogger(__name__)

TRIP_KM = 50.0
EVENT_GAP_HOURS = 3
EVENT_MIN_PHOTOS = 15
EVENT_KM = 10.0
RECENT_MIN_PHOTOS = 5      # a day with this many photos gets a "Today" / "Yesterday" story
RECENT_LOOKBACK_DAYS = 7   # new photos this recent make the day's stories rebuild
NEAR_DUP_COSINE = 0.95
NEAR_DUP_PHASH = 6
PHOTO_SECONDS = 3.0
VIDEO_MAX_SECONDS = 6.0


@dataclass
class Cand:
    id: int
    taken: datetime
    kind: str
    lat: float | None
    lon: float | None
    place: str | None
    sharpness: float
    brightness: float
    phash: int | None
    duration: float | None
    aesthetic: float | None
    face_area: float
    vec: np.ndarray | None
    score: float = 0.0
    laion: float | None = None  # LAION aesthetic score (about 1 to 10) when that model is installed


@dataclass
class Story:
    type: str
    key: str
    title: str
    subtitle: str | None
    items: list[Cand]
    weight: float = 1.0
    extra: dict[str, Any] = field(default_factory=dict)

    def id_for(self, user_id: int) -> str:
        return "story_" + hashlib.sha1(f"{user_id}:{self.type}:{self.key}".encode()).hexdigest()[:12]


# -- candidates --------------------------------------------------------------


def candidates(conn: sqlite3.Connection, user_id: int, where: str = "1", params: tuple = ()) -> list[Cand]:
    hide = ",".join(f"'{t}'" for t in sorted(HIDE_FROM_STORIES))
    rows = conn.execute(
        f"""
        SELECT m.id, m.taken_local, m.kind, m.lat, m.lon, m.place, m.sharpness, m.brightness, m.phash, m.duration,
               e.aesthetic, e.vec, m.aesthetic AS laion,
               (SELECT MAX(f.w * f.h) FROM faces f WHERE f.media_id = m.id AND f.removed = 0) AS face_area
        FROM media m LEFT JOIN embeddings e ON e.media_id = m.id
        WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0
          AND NOT EXISTS (SELECT 1 FROM story_hidden_media h WHERE h.user_id = m.user_id AND h.media_id = m.id)
          AND NOT EXISTS (SELECT 1 FROM tags t WHERE t.media_id = m.id AND t.label IN ({hide}) AND t.score >= 0.4)
          AND ({where})
        ORDER BY m.taken_local
        """,
        (user_id, *params),
    ).fetchall()
    return [
        Cand(
            r["id"], datetime.fromisoformat(r["taken_local"]), r["kind"], r["lat"], r["lon"], r["place"],
            r["sharpness"] or 0.0, r["brightness"] if r["brightness"] is not None else 0.5, r["phash"],
            r["duration"], r["aesthetic"], r["face_area"] or 0.0,
            np.frombuffer(r["vec"], dtype=np.float16).astype(np.float32) if r["vec"] else None,
            laion=r["laion"],
        )
        for r in rows
    ]


# -- picking the best photos ------------------------------------------------------


def score(c: Cand) -> float:
    sharp = min(1.0, math.log1p(c.sharpness) / math.log1p(1500.0))
    exposure = max(0.0, 1.0 - abs(c.brightness - 0.5) * 2.2)
    faces = 0.0 if c.face_area <= 0 else (1.0 if c.face_area >= 0.01 else 0.4)
    bonus = 0.1 if c.kind == "video" else 0.0
    laion = aesthetic_norm(c.laion)
    if laion is not None:
        # The LAION predictor already judges focus and light, so it carries most of the weight.
        return 0.15 * sharp + 0.10 * exposure + 0.20 * faces + 0.55 * laion + bonus
    aesthetic = 0.5 if c.aesthetic is None else 1 / (1 + math.exp(-c.aesthetic * 40))
    return 0.30 * sharp + 0.20 * exposure + 0.20 * faces + 0.30 * aesthetic + bonus


def _near_dup(a: Cand, b: Cand) -> bool:
    if a.vec is not None and b.vec is not None:
        return float(a.vec @ b.vec) > NEAR_DUP_COSINE
    if a.phash is not None and b.phash is not None:
        return hamming(a.phash, b.phash) <= NEAR_DUP_PHASH
    return False


def pick_best(cands: list[Cand], n_min: int = 8, n_max: int = 20) -> list[Cand]:
    if len(cands) < n_min:
        return []
    for c in cands:
        c.score = score(c)
    # Near duplicates: keep the sharper / better one.
    kept: list[Cand] = []
    for c in sorted(cands, key=lambda c: (-c.sharpness, -c.score)):
        if not any(_near_dup(c, k) for k in kept[-200:]):
            kept.append(c)
    if len(kept) < n_min:
        return []
    kept.sort(key=lambda c: c.taken)
    if len(kept) <= n_max:
        return kept
    # Cover different moments: best of each time slice, then fill with the best left.
    chosen: dict[int, Cand] = {}
    for b in np.array_split(np.arange(len(kept)), n_max):
        if len(b):
            best = max((kept[i] for i in b), key=lambda c: c.score)
            chosen[best.id] = best
    for c in sorted(kept, key=lambda c: -c.score):
        if len(chosen) >= n_max:
            break
        chosen.setdefault(c.id, c)
    return sorted(chosen.values(), key=lambda c: c.taken)


# -- home and trips -----------------------------------------------------------------


def compute_home(conn: sqlite3.Connection, user_id: int) -> tuple[float, float] | None:
    """The place where most photos are taken at night."""
    rows = conn.execute(
        f"""SELECT ROUND(m.lat, 1) AS la, ROUND(m.lon, 1) AS lo, COUNT(*) AS n FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.lat IS NOT NULL
              AND (CAST(substr(m.taken_local, 12, 2) AS INTEGER) >= 20 OR CAST(substr(m.taken_local, 12, 2) AS INTEGER) < 6)
            GROUP BY la, lo ORDER BY n DESC LIMIT 1""",
        (user_id,),
    ).fetchone()
    if not rows:
        rows = conn.execute(
            f"""SELECT ROUND(m.lat, 1) AS la, ROUND(m.lon, 1) AS lo, COUNT(*) AS n FROM media m
                WHERE m.user_id = ? AND {VISIBLE} AND m.lat IS NOT NULL GROUP BY la, lo ORDER BY n DESC LIMIT 1""",
            (user_id,),
        ).fetchone()
    if not rows:
        return None
    conn.execute("UPDATE users SET home_lat = ?, home_lon = ? WHERE id = ?", (rows["la"], rows["lo"], user_id))
    return rows["la"], rows["lo"]


@dataclass
class Trip:
    start: date
    end: date
    place: str


def find_trips(conn: sqlite3.Connection, user_id: int, home: tuple[float, float]) -> list[Trip]:
    rows = conn.execute(
        f"""SELECT substr(m.taken_local, 1, 10) AS d, m.lat, m.lon, m.place FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.lat IS NOT NULL ORDER BY m.taken_local""",
        (user_id,),
    ).fetchall()
    by_day: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_day.setdefault(r["d"], []).append(r)
    away: dict[date, Counter] = {}
    for d, rs in by_day.items():
        dists = sorted(haversine_km(home[0], home[1], r["lat"], r["lon"]) for r in rs)
        if dists[len(dists) // 2] > TRIP_KM:
            away[date.fromisoformat(d)] = Counter(r["place"] for r in rs if r["place"])
    trips: list[Trip] = []
    days = sorted(away)
    i = 0
    while i < len(days):
        j = i
        # Consecutive away days; a single day with no GPS photos does not end a trip.
        while j + 1 < len(days) and (days[j + 1] - days[j]).days <= 2:
            j += 1
        if (days[j] - days[i]).days >= 1:
            places = sum((away[d] for d in days[i : j + 1]), Counter())
            place = places.most_common(1)[0][0] if places else "a trip"
            trips.append(Trip(days[i], days[j], place))
        i = j + 1
    return trips


def _city(place: str | None) -> str:
    return (place or "").split(",")[0].strip() or "Somewhere new"


def _trip_title(t: Trip) -> str:
    city = _city(t.place)
    if (t.end - t.start).days <= 2 and t.start.weekday() >= 4:
        return f"Weekend in {city}"
    return f"{city}, {calendar.month_name[t.start.month]} {t.start.year}"


def _years_ago(n: int) -> str:
    return "1 year ago today" if n == 1 else f"{n} years ago today"


def _day_range(start: date, end: date) -> tuple[str, str]:
    return start.isoformat() + "T00:00:00", end.isoformat() + "T23:59:59"


def _rotate(items: list, d: date, salt: str):
    if not items:
        return None
    h = int(hashlib.sha1(f"{d.isoformat()}:{salt}".encode()).hexdigest(), 16)
    return items[h % len(items)]


# -- story finders -------------------------------------------------------------------


def stories_on_this_day(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    days = [d.strftime("%m-%d")]
    if d.month == 2 and d.day == 28 and not calendar.isleap(d.year):
        days.append("02-29")
    marks = ",".join("?" * len(days))
    cands = candidates(
        conn, user_id, f"substr(m.taken_local, 6, 5) IN ({marks}) AND substr(m.taken_local, 1, 4) < ?",
        (*days, f"{d.year:04d}"),
    )
    by_year: dict[int, list[Cand]] = {}
    for c in cands:
        by_year.setdefault(c.taken.year, []).append(c)
    out = []
    for year, cs in sorted(by_year.items(), key=lambda kv: -len(kv[1]))[:3]:
        items = pick_best(cs, n_min=3, n_max=20)
        if items:
            n = d.year - year
            place = Counter(c.place for c in items if c.place).most_common(1)
            out.append(Story("on_this_day", f"{year}-{d.strftime('%m-%d')}", _years_ago(n),
                             _city(place[0][0]) if place else f"{calendar.month_name[d.month]} {d.day}, {year}",
                             items, weight=1.0 + 0.05 * n))
    return out


def stories_trips(conn: sqlite3.Connection, user_id: int, d: date, trips: list[Trip]) -> list[Story]:
    out = []
    for t in trips:
        recent = 1 <= (d - t.end).days <= 3
        anniversary = t.start.year < d.year and t.start.strftime("%m-%d") == d.strftime("%m-%d")
        if not (recent or anniversary):
            continue
        lo, hi = _day_range(t.start, t.end)
        items = pick_best(candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi)))
        if items:
            sub = f"{d.year - t.start.year} years ago" if anniversary and d.year - t.start.year > 1 else (
                "1 year ago" if anniversary else f"{(t.end - t.start).days + 1} days")
            out.append(Story("trip", f"{t.start}:{t.end}", _trip_title(t), sub, items, weight=1.3))
    return out


def find_events(cands: list[Cand]) -> list[list[Cand]]:
    events, cur = [], []
    for c in cands:
        if cur and (c.taken - cur[-1].taken) > timedelta(hours=EVENT_GAP_HOURS):
            events.append(cur)
            cur = []
        cur.append(c)
    if cur:
        events.append(cur)
    out = []
    for ev in events:
        if len(ev) < EVENT_MIN_PHOTOS or (ev[-1].taken - ev[0].taken) > timedelta(hours=12):
            continue
        gps = [c for c in ev if c.lat is not None]
        if len(gps) >= 2:
            la, lo = float(np.median([c.lat for c in gps])), float(np.median([c.lon for c in gps]))
            if max(haversine_km(la, lo, c.lat, c.lon) for c in gps) > EVENT_KM:
                continue
        out.append(ev)
    return out


def stories_events(conn: sqlite3.Connection, user_id: int, d: date, skip_years: set[int]) -> list[Story]:
    out = []
    # Recent events (the last two days) and anniversaries of events on this day.
    lo, hi = _day_range(d - timedelta(days=2), d - timedelta(days=1))
    recent = candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi))
    ann = candidates(conn, user_id, "substr(m.taken_local, 6, 5) = ? AND substr(m.taken_local, 1, 4) < ?",
                     (d.strftime("%m-%d"), f"{d.year:04d}"))
    for ev in find_events(recent) + [e for e in find_events(ann) if e[0].taken.year not in skip_years]:
        items = pick_best(ev)
        if not items:
            continue
        start = ev[0].taken
        place = Counter(c.place for c in ev if c.place).most_common(1)
        where = _city(place[0][0]) if place else None
        title = f"{calendar.day_name[start.weekday()]} in {where}" if where else f"{calendar.month_name[start.month]} {start.day}, {start.year}"
        out.append(Story("event", start.isoformat(), title, f"{start.day} {calendar.month_name[start.month]} {start.year}", items, weight=1.1))
    return out


def stories_recent_days(conn: sqlite3.Connection, user_id: int, d: date, covered: set[date]) -> list[Story]:
    """Today and yesterday: any day with a few photos gets a story, unless an event or trip covers it."""
    out = []
    for back, label in ((0, "Today"), (1, "Yesterday")):
        day = d - timedelta(days=back)
        if day in covered:
            continue
        lo, hi = _day_range(day, day)
        cands = candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi))
        if len(cands) < RECENT_MIN_PHOTOS:
            continue
        items = pick_best(cands, n_min=RECENT_MIN_PHOTOS - 1, n_max=20)
        if not items:
            continue
        place = Counter(c.place for c in cands if c.place).most_common(1)
        sub = _city(place[0][0]) if place else f"{calendar.day_name[day.weekday()]}, {day.day} {calendar.month_name[day.month]}"
        # Keyed by the day, so the same story is "Today" and then "Yesterday", and stays hidden if dismissed.
        out.append(Story("event", f"day:{day.isoformat()}", label, sub, items, weight=1.2))
    return out


def _covered_days(stories: list[Story]) -> set[date]:
    days: set[date] = set()
    for s in stories:
        if s.type == "trip":
            start, end = (date.fromisoformat(x) for x in s.key.split(":"))
            days |= {start + timedelta(days=i) for i in range((end - start).days + 1)}
        elif s.type == "event" and not s.key.startswith("day:"):
            days.add(datetime.fromisoformat(s.key).date())
    return days


def needs_rebuild(conn: sqlite3.Connection, user_id: int, d: date, built_at: int) -> bool:
    """True when photos indexed after the last build belong to this day's stories."""
    row = conn.execute(
        """SELECT 1 FROM media WHERE user_id = ? AND status = 'indexed' AND indexed_at >= ?
           AND (substr(taken_local, 6, 5) = ? OR taken_local >= ?) LIMIT 1""",
        (user_id, built_at, d.strftime("%m-%d"), (d - timedelta(days=RECENT_LOOKBACK_DAYS)).isoformat()),
    ).fetchone()
    return row is not None


def stories_person(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    people = conn.execute(
        """SELECT p.id, p.name, COUNT(DISTINCT f.media_id) AS n FROM people p JOIN faces f ON f.person_id = p.id
           WHERE p.user_id = ? AND p.name IS NOT NULL AND p.hidden = 0 AND f.removed = 0
           GROUP BY p.id HAVING n >= ? ORDER BY p.id""",
        (user_id, PERSON_MIN_PHOTOS),
    ).fetchall()
    p = _rotate(list(people), d, "person")
    if p is None:
        return []
    cands = candidates(conn, user_id, "m.id IN (SELECT media_id FROM faces WHERE person_id = ? AND removed = 0)", (p["id"],))
    years = {c.taken.year for c in cands}
    if len(years) >= 2:
        title, key = f"{p['name']} through the years", f"{p['id']}:years:{d.isoformat()[:7]}"
    else:
        title, key = f"{p['name']}, {next(iter(years), d.year)}", f"{p['id']}:{d.isoformat()[:7]}"
    items = pick_best(cands, n_min=SMALL_MIN_PHOTOS)
    return [Story("person", key, title, None, items, weight=0.9)] if items else []


def stories_best_of(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    out = []
    if d.day == 1:
        prev = d - timedelta(days=1)
        ym = prev.strftime("%Y-%m")
        items = pick_best(candidates(conn, user_id, "substr(m.taken_local, 1, 7) = ?", (ym,)))
        if items:
            out.append(Story("best_of", ym, f"Best of {calendar.month_name[prev.month]} {prev.year}", None, items, 0.8))
    if (d.month, d.day) in ((12, 31), (1, 1)):
        year = d.year if d.month == 12 else d.year - 1
        items = pick_best(candidates(conn, user_id, "substr(m.taken_local, 1, 4) = ?", (f"{year:04d}",)), 8, 25)
        if items:
            out.append(Story("best_of", str(year), f"Best of {year}", None, items, 1.5))
    return out


def stories_throwback(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    cutoff = (d - timedelta(days=365)).isoformat()
    places = conn.execute(
        f"""SELECT m.place, COUNT(*) AS n, MAX(m.taken_local) AS last FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.place IS NOT NULL
            GROUP BY m.place HAVING n >= 10 AND last < ? ORDER BY m.place""",
        (user_id, cutoff),
    ).fetchall()
    # Not every day: roughly one day in three.
    if not places or int(hashlib.sha1(f"{d}:tb".encode()).hexdigest(), 16) % 3:
        return []
    p = _rotate(list(places), d, "throwback")
    items = pick_best(candidates(conn, user_id, "m.place = ?", (p["place"],)))
    if not items:
        return []
    return [Story("throwback", f"place:{p['place']}:{d.isoformat()[:7]}", f"Remember {_city(p['place'])}?",
                  f"Last visit {p['last'][:4]}", items, 0.7)]


THEME_MIN_PHOTOS = 12
THEME_MIN_YEARS = 3
NO_THEME = {"group", "selfie"}  # true in too many photos to make a story about


def stories_theme(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """One thing across the years ("Sunsets through the years"), roughly one day in three."""
    if int(hashlib.sha1(f"{d}:theme".encode()).hexdigest(), 16) % 3 != 1:
        return []
    skip = ",".join(f"'{t}'" for t in sorted(HIDE_FROM_STORIES | NO_THEME))
    labels = conn.execute(
        f"""SELECT t.label, COUNT(DISTINCT m.id) AS n, COUNT(DISTINCT substr(m.taken_local, 1, 4)) AS years,
                   MIN(substr(m.taken_local, 1, 4)) AS first, MAX(substr(m.taken_local, 1, 4)) AS last
            FROM tags t JOIN media m ON m.id = t.media_id
            WHERE m.user_id = ? AND {VISIBLE} AND t.score >= ? AND t.label NOT IN ({skip})
            GROUP BY t.label HAVING n >= ? AND years >= ? ORDER BY t.label""",
        (user_id, TAG_MIN_SCORE, THEME_MIN_PHOTOS, THEME_MIN_YEARS),
    ).fetchall()
    t = _rotate(list(labels), d, "theme")
    if t is None:
        return []
    from ..taglist import label_text

    items = pick_best(candidates(
        conn, user_id, "m.id IN (SELECT media_id FROM tags WHERE label = ? AND score >= ?)", (t["label"], TAG_MIN_SCORE)))
    if not items:
        return []
    return [Story("theme", f"{t['label']}:{d.isoformat()[:7]}", f"{label_text(t['label'])} through the years",
                  f"{t['first']}–{t['last']}", items, 0.75, extra={"label": t["label"]})]


# -- On this day, over the months and across the years -------------------------------------

MONTH_STORIES = 2   # at most this many "N months ago today" stories a day


def stories_months_ago(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """"1 month ago today", "3 months ago today": the same day of the month in the last 11 months.
    The two with the most photos; the same date a year ago belongs to On this day."""
    from ..timeline import MONTHS_BACK, months_back

    found = []
    for k in range(1, MONTHS_BACK + 1):
        day = months_back(d, k)
        if day is None:
            continue
        lo, hi = _day_range(day, day)
        cands = candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi))
        items = pick_best(cands, n_min=SMALL_MIN_PHOTOS - 1, n_max=20)
        if items:
            found.append((len(cands), k, day, cands, items))
    out = []
    for _, k, day, cands, items in sorted(found, key=lambda f: (-f[0], f[1]))[:MONTH_STORIES]:
        place = Counter(c.place for c in cands if c.place).most_common(1)
        sub = _city(place[0][0]) if place else f"{calendar.day_name[day.weekday()]}, {day.day} {calendar.month_name[day.month]}"
        title = "1 month ago today" if k == 1 else f"{k} months ago today"
        out.append(Story("on_this_day", f"months:{day.isoformat()}", title, sub, items, weight=0.95 + 0.01 * k))
    return out


def stories_through_the_years(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """This date across every earlier year in one story, when at least two years have photos."""
    days = [d.strftime("%m-%d")]
    if d.month == 2 and d.day == 28 and not calendar.isleap(d.year):
        days.append("02-29")
    marks = ",".join("?" * len(days))
    cands = candidates(conn, user_id, f"substr(m.taken_local, 6, 5) IN ({marks}) AND substr(m.taken_local, 1, 4) < ?",
                       (*days, f"{d.year:04d}"))
    years = sorted({c.taken.year for c in cands})
    if len(years) < 2:
        return []
    # Up to 5 of the best photos from each year, so a big year does not crowd out the others.
    per_year: list[Cand] = []
    for y in years:
        cs = [c for c in cands if c.taken.year == y]
        for c in cs:
            c.score = score(c)
        per_year += sorted(cs, key=lambda c: -c.score)[:5]
    items = pick_best(per_year, n_min=SMALL_MIN_PHOTOS, n_max=20)
    if not items:
        return []
    return [Story("on_this_day", f"years:{d.strftime('%m-%d')}",
                  f"{d.day} {calendar.month_name[d.month]} through the years", f"{years[0]}–{years[-1]}",
                  items, weight=1.05)]


# -- for small and young libraries ---------------------------------------------------------
#
# The finders above suit a library of many years. With a few hundred photos (or none with
# GPS) most days have no story at all, so these fill in: "This week, a year ago" whenever
# there is no exact "On this day", and the others only until the day has MIN_STORIES.
# They reuse existing types (on_this_day, throwback, best_of, event) so the apps need no change.

PERSON_MIN_PHOTOS = 6
SMALL_MIN_PHOTOS = 5
MIN_STORIES = 3
WEEK_DAYS = 3                # "this week" = the date plus or minus 3 days
REDISCOVER_AFTER_DAYS = 60


def _ago(n: int, unit: str) -> str:
    return f"1 {unit} ago" if n == 1 else f"{n} {unit}s ago"


def stories_this_week(conn: sqlite3.Connection, user_id: int, d: date, skip_years: set[int]) -> list[Story]:
    """The days around this date in earlier years, for years without an exact "On this day"."""
    days = [(d + timedelta(days=k)).strftime("%m-%d") for k in range(-WEEK_DAYS, WEEK_DAYS + 1)]
    marks = ",".join("?" * len(days))
    cands = candidates(conn, user_id, f"substr(m.taken_local, 6, 5) IN ({marks}) AND substr(m.taken_local, 1, 4) < ?",
                       (*days, f"{d.year:04d}"))
    by_year: dict[int, list[Cand]] = {}
    for c in cands:
        if c.taken.year not in skip_years:
            by_year.setdefault(c.taken.year, []).append(c)
    out = []
    for year, cs in sorted(by_year.items(), key=lambda kv: -len(kv[1]))[:2]:
        items = pick_best(cs, n_min=SMALL_MIN_PHOTOS, n_max=20)
        if items:
            n = d.year - year
            week = date(year, d.month, min(d.day, 28)).isocalendar()[1]
            out.append(Story("on_this_day", f"week:{year}-W{week:02d}", f"This week, {_ago(n, 'year')}",
                             f"{calendar.month_name[d.month]} {year}", items, weight=0.95))
    return out


def stories_month_ago(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """This month in an earlier year (the most recent one with enough photos)."""
    for year in range(d.year - 1, d.year - 30, -1):
        items = pick_best(candidates(conn, user_id, "substr(m.taken_local, 1, 7) = ?", (f"{year:04d}-{d.month:02d}",)),
                          n_min=SMALL_MIN_PHOTOS + 3)
        if items:
            return [Story("throwback", f"month:{year}-{d.month:02d}", f"{calendar.month_name[d.month]} {year}",
                          _ago(d.year - year, "year"), items, weight=0.85)]
    return []


def stories_week_highlights(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """The best of the last 7 days (not today: it has its own story), from at least three days
    so it is more than Yesterday again."""
    first, last = d - timedelta(days=7), d - timedelta(days=1)
    lo, hi = _day_range(first, last)
    items = pick_best(candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi)), n_min=SMALL_MIN_PHOTOS + 1)
    if not items or len({c.taken.date() for c in items}) < 3:
        return []
    y, w, _ = d.isocalendar()
    sub = f"{first.day} {calendar.month_abbr[first.month]} – {last.day} {calendar.month_abbr[last.month]}"
    return [Story("best_of", f"week-highlights:{y}-W{w:02d}", "Your week's highlights", sub, items, weight=0.85)]


def stories_month_highlights(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """The best of this month so far (to yesterday), from at least three days and reaching back
    past the last week (otherwise it is the week's highlights again). On the 1st, "Best of"
    covers the month that just ended instead."""
    if d.day == 1:
        return []
    lo, hi = _day_range(d.replace(day=1), d - timedelta(days=1))
    items = pick_best(candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi)), n_min=SMALL_MIN_PHOTOS + 3)
    days = {c.taken.date() for c in items} if items else set()
    if len(days) < 3 or min(days) >= d - timedelta(days=7):
        return []
    return [Story("best_of", f"month-highlights:{d.isoformat()[:7]}", f"Highlights of {calendar.month_name[d.month]}",
                  "This month so far", items, weight=0.8)]


# -- shuffle ---------------------------------------------------------------------------------

SHUFFLE_SCOPES = ("month", "year", "all")
SHUFFLE_SIZE = 15
SHUFFLE_MIN_SHARPNESS = 40.0
SHUFFLED = ", shuffled"                              # "December, shuffled", "2026, shuffled"
SHUFFLE_ALL_TITLE = "A shuffle through your photos"  # titles tell the shuffles apart (story music)
SHUFFLE_MIN_POOL = 20  # fewer photos than this and a shuffle is just "all of them" again


def shuffle_pool(conn: sqlite3.Connection, user_id: int, scope: str, d: date,
                 month: str | None = None, year: int | None = None) -> list[Cand]:
    """Photos worth shuffling: the story filters (no screenshots, documents, receipts, duplicates
    or photos hidden from stories) and not blurry. month: YYYY-MM, year: YYYY (default: d's)."""
    if scope == "month":
        where, params = "substr(m.taken_local, 1, 7) = ?", (month or d.isoformat()[:7],)
    elif scope == "year":
        where, params = "substr(m.taken_local, 1, 4) = ?", (f"{year or d.year:04d}",)
    elif scope == "all":
        where, params = "1", ()
    else:
        raise ValueError(scope)
    return [c for c in candidates(conn, user_id, f"m.kind = 'photo' AND {where}", params)
            if c.sharpness >= SHUFFLE_MIN_SHARPNESS]


def shuffle(pool: list[Cand], rng, n: int) -> list[Cand]:
    """A random mix of n photos without near-identical shots, in random order."""
    pool = list(pool)
    rng.shuffle(pool)
    out: list[Cand] = []
    for c in pool:
        if len(out) >= n:
            break
        if not any(_near_dup(c, k) for k in out):
            c.score = score(c)
            out.append(c)
    return out


def stories_shuffle(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """One shuffle a day, taking turns: this month, this year, all your photos. The mix is
    fixed for the day (seeded by the date) and new the next day. A scope with too few photos
    passes to the next one."""
    import random

    start = d.toordinal() % len(SHUFFLE_SCOPES)
    for k in range(len(SHUFFLE_SCOPES)):
        scope = SHUFFLE_SCOPES[(start + k) % len(SHUFFLE_SCOPES)]
        pool = shuffle_pool(conn, user_id, scope, d)
        if len(pool) < SHUFFLE_MIN_POOL:
            continue
        items = shuffle(pool, random.Random(f"{user_id}:{d}:{scope}"), SHUFFLE_SIZE)
        if len(items) < SMALL_MIN_PHOTOS + 3:
            continue
        title = {"month": f"{calendar.month_name[d.month]}{SHUFFLED}", "year": f"{d.year}{SHUFFLED}",
                 "all": SHUFFLE_ALL_TITLE}[scope]
        return [Story("throwback" if scope == "all" else "best_of", f"shuffle:{scope}:{d.isoformat()}", title,
                      "A random mix", items, weight=0.6)]
    return []


def stories_rediscover(conn: sqlite3.Connection, user_id: int, d: date) -> list[Story]:
    """A good older day picked for today: any day over 60 days ago with a few photos."""
    cutoff = (d - timedelta(days=REDISCOVER_AFTER_DAYS)).isoformat()
    days = [r[0] for r in conn.execute(
        f"""SELECT substr(m.taken_local, 1, 10) AS day FROM media m
            WHERE m.user_id = ? AND {VISIBLE} AND m.is_screenshot = 0 AND m.taken_local < ?
            GROUP BY day HAVING COUNT(*) >= ? ORDER BY day""",
        (user_id, cutoff, SMALL_MIN_PHOTOS),
    )]
    day = _rotate(days, d, "rediscover")
    if day is None:
        return []
    lo, hi = _day_range(date.fromisoformat(day), date.fromisoformat(day))
    cands = candidates(conn, user_id, "m.taken_local BETWEEN ? AND ?", (lo, hi))
    items = pick_best(cands, n_min=SMALL_MIN_PHOTOS - 1)
    if not items:
        return []
    when = date.fromisoformat(day)
    place = Counter(c.place for c in cands if c.place).most_common(1)
    sub = _city(place[0][0]) if place else "Rediscover this day"
    return [Story("event", f"rediscover:{day}", f"{calendar.day_name[when.weekday()]}, {when.day} "
                  f"{calendar.month_name[when.month]} {when.year}", sub, items, weight=0.7)]


# -- build and store -------------------------------------------------------------------


def _item_json(c: Cand) -> dict[str, Any]:
    dur = PHOTO_SECONDS if c.kind == "photo" else min(VIDEO_MAX_SECONDS, c.duration or PHOTO_SECONDS)
    return {"media_id": c.id, "duration": round(dur, 2), "caption": ""}


def build_stories(conn: sqlite3.Connection, user_id: int, d: date) -> list[str]:
    """Compute and store the stories shown on date d. Returns their ids."""
    stories: list[Story] = []
    otd = stories_on_this_day(conn, user_id, d)
    stories += otd
    stories += stories_through_the_years(conn, user_id, d)
    stories += stories_months_ago(conn, user_id, d)
    home = compute_home(conn, user_id)
    if home:
        stories += stories_trips(conn, user_id, d, find_trips(conn, user_id, home))
    stories += stories_events(conn, user_id, d, {int(s.key[:4]) for s in otd})
    stories += stories_recent_days(conn, user_id, d, _covered_days(stories))
    stories += stories_person(conn, user_id, d)
    stories += stories_best_of(conn, user_id, d)
    stories += stories_throwback(conn, user_id, d)
    stories += stories_theme(conn, user_id, d)
    if not otd:
        stories += stories_this_week(conn, user_id, d, set())
    stories += stories_week_highlights(conn, user_id, d)
    stories += stories_month_highlights(conn, user_id, d)
    stories += stories_shuffle(conn, user_id, d)
    # Small libraries: fill the day up to MIN_STORIES, skipping anything already shown today.
    for finder in (stories_month_ago, stories_rediscover):
        if len(stories) >= MIN_STORIES:
            break
        have = {s.id_for(user_id) for s in stories}
        stories += [s for s in finder(conn, user_id, d) if s.id_for(user_id) not in have]

    ids = []
    t = now()
    with transaction(conn):
        conn.execute("DELETE FROM stories WHERE user_id = ? AND for_date = ? AND hidden = 0", (user_id, d.isoformat()))
        for s in stories:
            sid = s.id_for(user_id)
            cover = max(s.items, key=lambda c: c.score)
            conn.execute(
                """INSERT INTO stories (id, user_id, for_date, type, title, subtitle, items, cover, score, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET for_date = excluded.for_date, title = excluded.title,
                     subtitle = excluded.subtitle, items = excluded.items, cover = excluded.cover,
                     score = excluded.score, created_at = excluded.created_at""",
                (sid, user_id, d.isoformat(), s.type, s.title, s.subtitle,
                 json.dumps([_item_json(c) for c in s.items]), cover.id,
                 s.weight * float(np.mean([c.score for c in s.items])), t),
            )
            ids.append(sid)
    return ids


def story_basis(r: sqlite3.Row) -> str:
    """What a story holds. The curator's title belongs to one basis: when the photos, the
    built title (a person's new name) or the subtitle change, the old one is no longer used."""
    ids = [i["media_id"] for i in json.loads(r["items"])]
    raw = json.dumps([r["type"], r["title"], r["subtitle"], ids])
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def ai_text(conn: sqlite3.Connection, r: sqlite3.Row) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM story_ai WHERE story_id = ? AND user_id = ? AND basis = ?", (r["id"], r["user_id"], story_basis(r))
    ).fetchone()


def story_json(conn: sqlite3.Connection, r: sqlite3.Row, hidden_media: set[int] | None = None) -> dict[str, Any]:
    """A story as the app reads it: items are media objects plus duration and caption."""
    from ..timeline import media_by_ids

    ai = ai_text(conn, r)
    ai_captions = {int(k): v for k, v in json.loads(ai["captions"]).items()} if ai else {}
    slots = [i for i in json.loads(r["items"]) if not hidden_media or i["media_id"] not in hidden_media]
    media = {m["id"]: m for m in media_by_ids(conn, r["user_id"], [i["media_id"] for i in slots])}
    items = []
    for i in slots:
        m = media.get(i["media_id"])
        if m is None:  # file gone from Seafile since the story was built
            continue
        caption = ai_captions.get(i["media_id"]) or i.get("caption", "")
        items.append(m | {"media_id": i["media_id"], "duration": i["duration"], "caption": caption})
    ids = [i["id"] for i in items]
    cover = r["cover"] if r["cover"] in ids else (ids[0] if ids else None)
    title = ai["title"] if ai else r["title"]
    subtitle = (ai["subtitle"] if ai and ai["subtitle"] else r["subtitle"]) or ""
    return {
        "id": r["id"], "type": r["type"], "title": title, "subtitle": subtitle,
        "date": r["for_date"], "items": items, "cover": cover,
        "cover_thumb": f"/memories/v1/media/{cover}/thumb?size=1024" if cover else None,
        "video": f"/memories/v1/stories/{r['id']}/video",
    }
