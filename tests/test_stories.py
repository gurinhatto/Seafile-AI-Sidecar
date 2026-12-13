import json
from datetime import date, datetime, timedelta

from helpers import add_media, add_user

from memories.db import now
from memories.stories import builder


def test_pick_best_removes_near_duplicates_and_keeps_time_order(conn):
    u = add_user(conn, "a@x")
    base = datetime(2024, 7, 1, 9)
    for i in range(40):
        add_media(conn, u, (base + timedelta(minutes=10 * i)).isoformat(), phash=i * 1_000_003, sharpness=50 + i)
    # 5 near-identical shots (same phash) of one scene
    for i in range(5):
        add_media(conn, u, (base + timedelta(minutes=1 + i)).isoformat(), phash=42, sharpness=10 + i)
    picked = builder.pick_best(builder.candidates(conn, u))
    assert 8 <= len(picked) <= 20
    assert [c.taken for c in picked] == sorted(c.taken for c in picked)
    assert sum(1 for c in picked if c.phash == 42) <= 1


def test_too_few_photos_make_no_story(conn):
    u = add_user(conn, "a@x")
    for i in range(3):
        add_media(conn, u, f"2024-07-01T10:00:0{i}")
    assert builder.pick_best(builder.candidates(conn, u)) == []


def test_build_stories_on_this_day_trip_and_hide(conn):
    u = add_user(conn, "a@x")
    home = (-25.97, 32.57)  # Maputo
    # Home photos, many at night.
    for i in range(30):
        add_media(conn, u, f"2025-0{1 + i % 6}-{1 + i % 27:02d}T21:00:00", lat=home[0], lon=home[1], place="Maputo, Mozambique")
    # Three years ago today: 10 photos.
    for i in range(10):
        add_media(conn, u, f"2023-12-10T1{i % 10}:00:00", lat=home[0], lon=home[1], place="Maputo, Mozambique", phash=i * 7919)
    # A weekend trip to Inhambane that ended two days ago (Fri 5 - Sun 7 Dec 2026), ~370 km away.
    for i in range(24):
        day = 5 + i % 3
        add_media(conn, u, f"2026-12-0{day}T{8 + i % 10:02d}:{i:02d}:00", lat=-23.86, lon=35.38,
                  place="Inhambane, Mozambique", phash=i * 104729)
    d = date(2026, 12, 9)
    ids = builder.build_stories(conn, u, d)
    rows = {r["type"]: r for r in conn.execute("SELECT * FROM stories WHERE user_id = ?", (u,))}
    assert rows["trip"]["title"] == "Weekend in Inhambane"
    assert len(ids) >= 1

    ids = builder.build_stories(conn, u, date(2026, 12, 10))
    titles = {r["title"] for r in conn.execute("SELECT title FROM stories WHERE for_date = '2026-12-10'")}
    assert "3 years ago today" in titles

    # Dismiss the trip: it does not come back on the next day it would show.
    trip_id = rows["trip"]["id"]
    conn.execute("UPDATE stories SET hidden = 1 WHERE id = ?", (trip_id,))
    builder.build_stories(conn, u, date(2026, 12, 10))
    assert conn.execute("SELECT hidden FROM stories WHERE id = ?", (trip_id,)).fetchone()[0] == 1


def test_stories_api_and_hidden_photo_never_returns(client, seafile, conn):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    for i in range(6):
        add_media(conn, uid, f"2020-12-10T1{i}:00:00", phash=i * 99991)
    stories = client.get("/memories/v1/stories?date=2026-12-10", headers=h).json()["stories"]
    assert stories and stories[0]["title"] == "6 years ago today"
    sid, first = stories[0]["id"], stories[0]["items"][0]["media_id"]
    assert client.post(f"/memories/v1/stories/{sid}/hide", json={"media_id": first}, headers=h).status_code == 200
    story = client.get(f"/memories/v1/stories/{sid}", headers=h).json()
    assert first not in [i["media_id"] for i in story["items"]]

    # Another user cannot see or hide it.
    other = seafile.add_user("ben", "pw", "ben@example.com")
    ho = {"Authorization": f"Token {other}"}
    assert client.get(f"/memories/v1/stories/{sid}", headers=ho).status_code == 404
    assert client.post(f"/memories/v1/stories/{sid}/hide", headers=ho).status_code == 404
    assert client.get("/memories/v1/stories?date=2026-12-10", headers=ho).json()["stories"] == []


def test_today_and_yesterday_stories(conn):
    u = add_user(conn, "a@x")
    d = date(2026, 12, 11)
    for i in range(6):
        add_media(conn, u, f"2026-12-11T1{i}:00:00", phash=i * 99991, place="Maputo, Mozambique")
    for i in range(5):
        add_media(conn, u, f"2026-12-10T1{i}:30:00", phash=i * 1_000_003)
    for i in range(4):  # too few for a story
        add_media(conn, u, f"2026-12-09T1{i}:30:00", phash=i * 104729)
    builder.build_stories(conn, u, d)
    rows = {r["title"]: r for r in conn.execute("SELECT * FROM stories WHERE for_date = '2026-12-11'")}
    assert set(rows) == {"Today", "Yesterday"}
    assert rows["Today"]["id"] == builder.Story("event", "day:2026-12-11", "", None, []).id_for(u)
    assert rows["Today"]["subtitle"] == "Maputo"
    assert len(json.loads(rows["Yesterday"]["items"])) >= 4


def test_event_covers_its_day(conn):
    u = add_user(conn, "a@x")
    base = datetime(2026, 12, 10, 12)
    for i in range(20):  # a party yesterday: an event story, so no separate "Yesterday"
        add_media(conn, u, (base + timedelta(minutes=10 * i)).isoformat(), phash=i * 1_000_003)
    builder.build_stories(conn, u, date(2026, 12, 11))
    titles = [r["title"] for r in conn.execute("SELECT title FROM stories WHERE type = 'event'")]
    assert len(titles) == 1 and titles[0] != "Yesterday"


def test_new_photos_rebuild_the_days_stories(client, seafile, conn):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    assert client.get("/memories/v1/stories?date=2026-12-11", headers=h).json()["stories"] == []
    for i in range(5):
        add_media(conn, uid, f"2026-12-10T1{i}:00:00", phash=i * 99991, indexed_at=now())
    stories = client.get("/memories/v1/stories?date=2026-12-11", headers=h).json()["stories"]
    assert [s["title"] for s in stories] == ["Yesterday"]
    assert not builder.needs_rebuild(conn, uid, date(2026, 12, 11), now() + 1)


def test_small_young_library_still_gets_stories(conn):
    """Like a real first library: 2025 and 2026 only, no GPS, nothing on the exact date a year ago."""
    from datetime import date as _date

    u = add_user(conn, "small@x")
    n = iter(range(1, 10_000))

    def photo(ts):
        return add_media(conn, u, ts, phash=next(n) * 1_000_003, sharpness=150.0)

    for day in (11, 15):  # around 13 December 2025, but not on it
        for h in range(4):
            photo(f"2025-12-{day}T1{h}:00:00")
    for day in range(1, 9):  # more of December 2025
        photo(f"2025-12-0{day}T12:00:00")
    for day in (20, 24, 28):  # November 2026: a few days of recent photos
        for h in range(3):
            photo(f"2026-11-{day}T1{h}:00:00")
    for h in range(6):  # an older day worth rediscovering
        photo(f"2026-03-07T1{h}:00:00")
    # A named person with 6 photos (the old rule needed 10).
    pid = conn.execute("INSERT INTO people (user_id, name, created_at) VALUES (?, 'Rosa', 0)", (u,)).lastrowid
    for h in range(6):
        mid = photo(f"2026-02-1{h}T10:00:00")
        conn.execute("""INSERT INTO faces (media_id, user_id, x, y, w, h, embedding, model_version, person_id)
                        VALUES (?, ?, 0.1, 0.1, 0.2, 0.2, x'00', 'v', ?)""", (mid, u, pid))

    d = _date(2026, 12, 13)
    builder.build_stories(conn, u, d)
    rows = conn.execute("SELECT type, title, subtitle FROM stories WHERE for_date = ?", (d.isoformat(),)).fetchall()
    titles = {r["title"]: r for r in rows}
    assert "This week, 1 year ago" in titles and titles["This week, 1 year ago"]["type"] == "on_this_day"
    assert "Rosa, 2026" in titles
    assert len(rows) >= 3  # filled up to MIN_STORIES
    # Only story types the apps already know.
    assert {r["type"] for r in rows} <= {"on_this_day", "trip", "event", "person", "best_of", "throwback", "theme"}

    # The fillers on their own: December a year ago, an older day.
    assert [s.title for s in builder.stories_month_ago(conn, u, d)] == ["December 2025"]
    assert builder.stories_rediscover(conn, u, d)[0].subtitle == "Rediscover this day"


def test_on_this_day_over_months_and_years(conn):
    from datetime import date as _date

    from memories import timeline

    u = add_user(conn, "otd@x")
    n = iter(range(1, 10_000))

    def day(ts_day, count):
        return [add_media(conn, u, f"{ts_day}T1{h}:00:00", phash=next(n) * 1_000_003, sharpness=150.0)
                for h in range(count)]

    day("2026-11-13", 5)   # 1 month ago today
    day("2026-09-13", 6)   # 3 months ago today
    day("2026-08-13", 2)   # too few
    day("2025-12-13", 4)   # 1 year ago today
    day("2024-12-13", 4)   # 2 years ago today

    d = _date(2026, 12, 13)
    months = builder.stories_months_ago(conn, u, d)
    assert [(s.title, s.type) for s in months] == [("3 months ago today", "on_this_day"), ("1 month ago today", "on_this_day")]
    years = builder.stories_through_the_years(conn, u, d)
    assert [(s.title, s.subtitle) for s in years] == [("13 December through the years", "2024–2025")]
    assert {c.taken.year for c in years[0].items} == {2024, 2025}

    builder.build_stories(conn, u, d)
    titles = {r[0] for r in conn.execute("SELECT title FROM stories WHERE for_date = ?", (d.isoformat(),))}
    assert {"1 year ago today", "2 years ago today", "13 December through the years",
            "1 month ago today", "3 months ago today"} <= titles

    # The On this day endpoint has the months too (3 photos or more), newest first.
    otd = timeline.on_this_day(conn, u, d)
    assert list(otd["years"]) == ["2025", "2024"] and list(otd["months"]) == ["2026-11", "2026-09"]
    # The 31st: months without that day are skipped, not moved.
    assert timeline.months_back(_date(2026, 12, 31), 1) is None and timeline.months_back(_date(2026, 3, 31), 1) is None
    assert timeline.months_back(_date(2026, 1, 15), 2) == _date(2025, 11, 15)


def test_week_and_month_highlights(conn):
    from datetime import date as _date

    u = add_user(conn, "hl@x")
    n = iter(range(1, 10_000))

    def day(ts_day, count):
        for h in range(count):
            add_media(conn, u, f"{ts_day}T1{h}:00:00", phash=next(n) * 1_000_003, sharpness=150.0)

    d = _date(2026, 12, 13)
    day("2026-12-13", 3)  # today: not part of either
    day("2026-12-08", 4)
    day("2026-12-11", 4)
    day("2026-12-12", 3)
    day("2026-12-02", 3)
    day("2026-11-30", 5)  # last month: not in December's highlights

    week = builder.stories_week_highlights(conn, u, d)
    assert [s.title for s in week] == ["Your week's highlights"] and week[0].type == "best_of"
    assert {c.taken.date().isoformat() for c in week[0].items} == {"2026-12-08", "2026-12-11", "2026-12-12"}
    assert week[0].subtitle == "6 Dec – 12 Dec"

    month = builder.stories_month_highlights(conn, u, d)
    assert [s.title for s in month] == ["Highlights of December"]
    assert {c.taken.date().isoformat() for c in month[0].items} == {"2026-12-02", "2026-12-08", "2026-12-11", "2026-12-12"}

    # A single day is not a week; the 1st has no month so far; a month that is only this week
    # repeats the week's highlights.
    assert builder.stories_week_highlights(conn, u, _date(2026, 12, 10)) == []
    assert builder.stories_month_highlights(conn, u, _date(2026, 12, 1)) == []
    conn.execute("DELETE FROM media WHERE user_id = ? AND taken_local < '2026-12-06'", (u,))
    assert builder.stories_month_highlights(conn, u, d) == []


def test_shuffle_is_random_but_fixed_for_the_day(conn):
    from datetime import date as _date

    u = add_user(conn, "shuffle@x")
    ids = []
    for i in range(60):
        y, m = (2025, 3) if i < 10 else (2026, 12 if i < 35 else 6)
        ids.append(add_media(conn, u, f"{y}-{m:02d}-{1 + i % 28:02d}T12:00:00",
                             phash=(i + 1) * 1_000_003, sharpness=150.0))
    add_media(conn, u, "2026-12-05T12:00:00", sharpness=5.0)  # blurry: never shuffled

    d = _date(2026, 12, 13)
    month = builder.shuffle_pool(conn, u, "month", d)
    year = builder.shuffle_pool(conn, u, "year", d)
    everything = builder.shuffle_pool(conn, u, "all", d)
    assert len(month) == 25 and len(year) == 50 and len(everything) == 60

    a = builder.stories_shuffle(conn, u, d)
    b = builder.stories_shuffle(conn, u, d)
    assert len(a) == 1 and [c.id for c in a[0].items] == [c.id for c in b[0].items]  # same all day
    taken = [c.taken for c in a[0].items]
    assert taken != sorted(taken)  # not in time order
    assert a[0].title in {"December, shuffled", "2026, shuffled", "A shuffle through your photos"}

    # Over three days each scope gets its turn, each with its own mix.
    days = [d + timedelta(days=k) for k in range(3)]
    stories = [builder.stories_shuffle(conn, u, x)[0] for x in days]
    assert {s.key.split(":")[1] for s in stories} == {"month", "year", "all"}
    assert all(s.type in {"best_of", "throwback"} for s in stories)

    # A small library has no shuffle: it would only be all its photos again.
    small = add_user(conn, "small-shuffle@x")
    for i in range(12):
        add_media(conn, small, f"2026-12-{1 + i:02d}T12:00:00", phash=(i + 1) * 999_983, sharpness=150.0)
    assert builder.stories_shuffle(conn, small, d) == []


def test_shuffle_api(client, seafile, conn):
    token = seafile.add_user("sh", "pw", "sh@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    for i in range(30):
        add_media(conn, uid, f"{2024 + i % 2}-05-{1 + i % 28:02d}T12:00:00", phash=(i + 1) * 1_000_003, sharpness=150.0)

    r = client.get("/memories/v1/shuffle?scope=year&year=2024&limit=10&seed=abc", headers=h).json()
    assert r["total"] == 15 and len(r["items"]) == 10 and r["seed"] == "abc"
    assert all(m["taken_local"].startswith("2024") for m in r["items"])
    again = client.get("/memories/v1/shuffle?scope=year&year=2024&limit=10&seed=abc", headers=h).json()
    assert [m["id"] for m in again["items"]] == [m["id"] for m in r["items"]]

    m = client.get("/memories/v1/shuffle?scope=month&month=2025-05", headers=h).json()
    assert m["total"] == 15 and m["seed"]
    assert client.get("/memories/v1/shuffle?scope=decade", headers=h).status_code == 422
