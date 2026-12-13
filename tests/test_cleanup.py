"""Clean up groups and Best of a year."""

from helpers import add_media

API = "/memories/v1"


def _user(client, seafile, name="ana"):
    token = seafile.add_user(name, "pw", f"{name}@example.com")
    h = {"Authorization": f"Token {token}"}
    return h, client.get(f"{API}/auth/me", headers=h).json()["id"]


def _n():
    _n.i = getattr(_n, "i", 0) + 1
    return _n.i * 1_000_003  # distinct perceptual hashes: no near duplicates by accident


def _library(conn, uid):
    ids = {}
    ids["original"] = add_media(conn, uid, "2025-03-01T10:00:00", size=4_000_000, phash=_n())
    ids["dups"] = [add_media(conn, uid, "2025-03-01T10:00:00", size=s, phash=_n(), dup_of=ids["original"])
                   for s in (3_000_000, 5_000_000)]
    ids["blurry"] = [add_media(conn, uid, f"2025-04-0{i + 1}T10:00:00", sharpness=s, phash=_n())
                     for i, s in enumerate((35.0, 10.0, 20.0))]
    ids["shots"] = [add_media(conn, uid, f"2025-05-0{i + 1}T10:00:00", is_screenshot=1, phash=_n()) for i in range(2)]
    # 40 sharp photos with LAION scores 3.0..6.9 (higher is nicer), 10 per day over 4 days.
    ids["scored"] = [add_media(conn, uid, f"2025-06-0{1 + i // 10}T{10 + i % 10:02d}:00:00", aesthetic=3.0 + i / 10,
                               sharpness=200.0, phash=_n()) for i in range(40)]
    return ids


def test_cleanup_groups(client, seafile, conn):
    h, uid = _user(client, seafile)
    ids = _library(conn, uid)
    groups = {g["id"]: g for g in client.get(f"{API}/cleanup", headers=h).json()["groups"]}
    assert list(groups) == ["duplicates", "blurry", "low_quality", "screenshots"]

    d = groups["duplicates"]
    assert d["count"] == 2 and d["bytes"] == 8_000_000 and d["subtitle"] == "2 extra copies · 8 MB"
    assert [m["id"] for m in d["preview"]] == [ids["dups"][1], ids["dups"][0]]  # biggest first
    assert {m["duplicate_of"] for m in d["preview"]} == {ids["original"]}
    assert d["preview"][0]["repo_id"] and d["preview"][0]["path"]  # the app needs them to move it to the bin

    b = groups["blurry"]
    assert b["count"] == 3 and [m["id"] for m in b["preview"]] == [ids["blurry"][1], ids["blurry"][2], ids["blurry"][0]]
    # Bottom 5% of 40 scored photos = the 2 lowest; blurry and screenshots are not counted twice.
    assert [m["id"] for m in groups["low_quality"]["preview"]] == ids["scored"][:2]
    assert [m["id"] for m in groups["screenshots"]["preview"]] == [ids["shots"][1], ids["shots"][0]]  # newest first

    # Favourites are never offered for clean up.
    fav = client.get(f"{API}/cleanup", params={"favourites": str(ids["scored"][0])}, headers=h).json()["groups"]
    assert [m["id"] for m in next(g for g in fav if g["id"] == "low_quality")["preview"]] == [ids["scored"][1]]

    # Paging through a group.
    p1 = client.get(f"{API}/cleanup/blurry", params={"limit": 2}, headers=h).json()
    p2 = client.get(f"{API}/cleanup/blurry", params={"limit": 2, "cursor": p1["next_cursor"]}, headers=h).json()
    assert [m["id"] for m in p1["items"] + p2["items"]] == [ids["blurry"][1], ids["blurry"][2], ids["blurry"][0]]
    assert p2["next_cursor"] is None
    assert client.get(f"{API}/cleanup/blurry", params={"cursor": "nonsense"}, headers=h).status_code == 400
    assert client.get(f"{API}/cleanup/everything", headers=h).status_code == 404

    # Another user: nothing, and empty groups are left out.
    oh, _ = _user(client, seafile, "ben")
    assert client.get(f"{API}/cleanup", headers=oh).json() == {"groups": []}
    assert client.get(f"{API}/cleanup/duplicates", headers=oh).json() == {"items": [], "next_cursor": None}


def test_best_of_a_year(client, seafile, conn):
    h, uid = _user(client, seafile)
    ids = _library(conn, uid)
    add_media(conn, uid, "2024-08-01T10:00:00", aesthetic=9.0, sharpness=300.0, phash=_n())
    doc = add_media(conn, uid, "2025-06-05T10:00:00", aesthetic=9.9, sharpness=300.0, phash=_n())
    conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, 'document', 0.9)", (doc,))

    res = client.get(f"{API}/best", params={"limit": 20}, headers=h).json()
    assert res["years"] == [2025, 2024] and res["year"] == 2025
    got = [m["id"] for m in res["items"]]
    # Best first, at most 4 a day: the 4 best of each of the 4 days of scored photos, then the
    # (unscored) original that the duplicates point to.
    assert len(got) == 17 and got[0] == ids["scored"][39] and ids["original"] in got
    days = [m["taken_local"][:10] for m in res["items"]]
    assert max(days.count(d) for d in set(days)) == 4
    # No documents, screenshots, duplicates or blurry photos.
    assert not set(got) & {doc, *ids["shots"], *ids["dups"], *ids["blurry"]}

    old = client.get(f"{API}/best", params={"year": 2024}, headers=h).json()
    assert old["year"] == 2024 and len(old["items"]) == 1
    oh, _ = _user(client, seafile, "ben")
    assert client.get(f"{API}/best", headers=oh).json() == {"years": [], "year": None, "items": []}
