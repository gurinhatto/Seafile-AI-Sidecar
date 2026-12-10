from datetime import date

from helpers import add_media, add_user

from memories import timeline as tl


def test_on_this_day_basic_and_skip_small_years(conn):
    u = add_user(conn, "a@x")
    for i in range(3):
        add_media(conn, u, f"2022-12-10T10:00:{i * 10:02d}")
    add_media(conn, u, "2021-12-10T10:00:00")  # only one photo that year -> skipped
    add_media(conn, u, "2026-12-10T10:00:00")  # this year -> not a memory
    add_media(conn, u, "2022-12-11T10:00:00")  # other day
    add_media(conn, u, "2020-12-10T10:00:00", is_screenshot=1)  # screenshots stay out of memories
    out = tl.on_this_day(conn, u, date(2026, 12, 10))
    assert list(out["years"]) == ["2022"] and len(out["years"]["2022"]) == 3
    assert out["window_days"] == 0


def test_on_this_day_single_year_kept_even_if_small(conn):
    u = add_user(conn, "a@x")
    add_media(conn, u, "2021-12-10T10:00:00")
    assert list(tl.on_this_day(conn, u, date(2026, 12, 10))["years"]) == ["2021"]


def test_on_this_day_window_when_empty(conn):
    u = add_user(conn, "a@x")
    add_media(conn, u, "2020-12-12T10:00:00")
    add_media(conn, u, "2020-12-20T10:00:00")
    out = tl.on_this_day(conn, u, date(2026, 12, 10))
    assert out["window_days"] == 3
    assert [i["taken_local"] for v in out["years"].values() for i in v] == ["2020-12-12T10:00:00"]


def test_leap_day_shows_on_feb_28(conn):
    u = add_user(conn, "a@x")
    add_media(conn, u, "2024-02-29T12:00:00")
    assert list(tl.on_this_day(conn, u, date(2027, 2, 28))["years"]) == ["2024"]
    # In a leap year, 29 Feb has its own day.
    add_media(conn, u, "2020-02-28T12:00:00")
    assert list(tl.on_this_day(conn, u, date(2028, 2, 28))["years"]) == ["2020"]


def test_timeline_keyset_paging_and_bursts(conn):
    u = add_user(conn, "a@x")
    ids = [add_media(conn, u, f"2024-05-{d:02d}T12:00:00") for d in range(1, 11)]
    burst = [add_media(conn, u, f"2024-05-11T09:00:0{s}") for s in (0, 1, 2)]
    add_media(conn, u, "2024-05-12T09:00:00", dup_of=ids[0])  # duplicate: hidden
    seen, cursor = [], None
    while True:
        page = tl.timeline(conn, u, cursor, 4)
        for d in page["days"]:
            for item in d["items"]:
                seen.append(item["id"])
                if "stack" in item:
                    assert sorted(item["stack"]["ids"]) == burst
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 11  # 10 singles + 1 burst stack
    assert seen[-1] == ids[0]


def test_groupings(conn):
    u = add_user(conn, "a@x")
    add_media(conn, u, "2024-03-01T10:00:00", place="Maputo, Mozambique", lat=-25.96, lon=32.58)
    add_media(conn, u, "2024-03-02T10:00:00", place="Maputo, Mozambique", sharpness=999.0, lat=-25.98, lon=32.56)
    best = conn.execute("SELECT MAX(id) FROM media").fetchone()[0]
    add_media(conn, u, "2023-07-01T10:00:00", place="Inhambane, Mozambique", lat=-23.86, lon=35.38)
    add_media(conn, u, "2023-07-02T10:00:00", lat=-10.0, lon=40.0)  # GPS but no city name
    assert [(y["year"], y["count"]) for y in tl.years(conn, u)] == [(2024, 2), (2023, 2)]
    assert tl.months(conn, u, 2024)[0]["cover"] == best
    assert [d["date"] for d in tl.days(conn, u, "2024-03")] == ["2024-03-02", "2024-03-01"]
    places = tl.places(conn, u)
    assert [(p["name"], p["count"]) for p in places][0] == ("Maputo, Mozambique", 2)
    assert places[0]["lat"] == -25.97 and places[0]["lon"] == 32.57
    assert places[0]["cover"]["id"] == best and places[0]["cover"]["taken_local"]  # cover is a media object
    assert "-10.0, 40.0" in [p["name"] for p in places]
