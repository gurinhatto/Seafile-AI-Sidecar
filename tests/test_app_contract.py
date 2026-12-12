"""The endpoints and JSON shapes the mobile app reads (Seafile-Photo-Apps docs/API_CONTRACT.md)."""

import time

from conftest import FakeFile, jpeg_bytes
from helpers import add_media

from memories import files as files_mod
from memories.config import get_settings
from memories.indexer.crawler import crawl_user
from memories.seafile import SeafileClient

MEDIA_KEYS = {"id", "name", "path", "repo_id", "kind", "taken_local", "date_source", "width", "height",
              "place", "camera", "tags", "lat", "lon"}


def _user(client, seafile, name="ana"):
    token = seafile.add_user(name, "pw", f"{name}@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    return token, h, uid


def _tag(conn, mid, label, score=0.8):
    conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, ?, ?)", (mid, label, score))


def test_media_shape_timeline_and_on_this_day(client, seafile, conn):
    _, h, uid = _user(client, seafile)
    a = add_media(conn, uid, "2024-12-10T10:00:00", place="Maputo, Mozambique", lat=-25.9, lon=32.5,
                  camera="Pixel 8", width=4000, height=3000)
    _tag(conn, a, "beach")
    _tag(conn, a, "sunset", 0.1)  # too weak to show
    page = client.get("/memories/v1/timeline?limit=300", headers=h).json()
    item = page["items"][0]
    assert MEDIA_KEYS <= set(item) and item["tags"] == ["beach"] and item["name"] == item["path"].lstrip("/")
    assert page["next_cursor"] is None
    otd = client.get("/memories/v1/on-this-day?date=2026-12-10", headers=h).json()
    assert list(otd["years"]) == ["2024"] and otd["years"]["2024"][0]["id"] == a


def test_stories_items_are_media(client, seafile, conn):
    _, h, uid = _user(client, seafile)
    for i in range(5):
        add_media(conn, uid, f"2020-12-10T1{i}:00:00", phash=i * 99991)
    story = client.get("/memories/v1/stories?date=2026-12-10", headers=h).json()["stories"][0]
    assert {"id", "type", "title", "subtitle", "items"} <= set(story)
    assert isinstance(story["subtitle"], str)
    assert MEDIA_KEYS <= set(story["items"][0]) and "duration" in story["items"][0]


def test_albums_and_items(client, seafile, conn):
    _, h, uid = _user(client, seafile)
    ids = [add_media(conn, uid, f"2023-0{1 + i % 5}-01T10:00:00", place="Maputo, Mozambique") for i in range(6)]
    for mid in ids:
        _tag(conn, mid, "beach")
    add_media(conn, uid, "2021-05-05T10:00:00")
    albums = client.get("/memories/v1/albums", headers=h).json()["albums"]
    by_id = {a["id"]: a for a in albums}
    assert by_id["place:Maputo, Mozambique"]["group"] == "Places" and by_id["place:Maputo, Mozambique"]["title"] == "Maputo"
    assert by_id["tag:beach"]["group"] == "Things" and by_id["tag:beach"]["count"] == 6
    assert by_id["year:2021"]["group"] == "Years" and by_id["year:2023"]["count"] == 6
    assert all(isinstance(a["cover"], dict) and "taken_local" in a["cover"] for a in albums)
    for aid, n in (("place:Maputo, Mozambique", 6), ("tag:beach", 6), ("year:2021", 1)):
        r = client.get(f"/memories/v1/albums/{aid}/items", headers=h)
        assert r.status_code == 200 and len(r.json()["items"]) == n
    assert client.get("/memories/v1/albums/bogus/items", headers=h).status_code == 404


def test_search_falls_back_to_words_without_models(client, seafile, conn):
    _, h, uid = _user(client, seafile)
    dog = add_media(conn, uid, "2024-01-01T10:00:00")
    _tag(conn, dog, "pets")
    maputo = add_media(conn, uid, "2023-03-01T10:00:00", place="Maputo, Mozambique")
    add_media(conn, uid, "2022-01-01T10:00:00", path="/Trips/kruger-park.jpg")
    r = client.get("/memories/v1/search?q=dog", headers=h).json()
    assert r["mode"] == "text" and [i["id"] for i in r["items"]] == [dog]
    assert [i["id"] for i in client.get("/memories/v1/search?q=maputo", headers=h).json()["items"]] == [maputo]
    assert len(client.get("/memories/v1/search?q=kruger", headers=h).json()["items"]) == 1
    assert [i["id"] for i in client.get("/memories/v1/search?q=march 2023", headers=h).json()["items"]] == [maputo]


def _crawl_files(client, seafile, conn):
    token, h, uid = _user(client, seafile)
    seafile.add_repo("ana@example.com", "mine", "My Library")
    seafile.repos["ana@example.com"][-1]["type"] = "repo"
    seafile.add_repo("ana@example.com", "team", "Team")
    seafile.repos["ana@example.com"][-1]["type"] = "grepo"
    seafile.add_repo("ana@example.com", "vault", "Vault", encrypted=True)
    now = int(time.time())
    for path, size, age in [("/Docs/Plan.pdf", 1000, 1), ("/Docs/Budget.xlsx", 2000, 400), ("/Docs/notes.txt", 10, 2),
                            ("/Videos/holiday.mp4", 80_000_000, 3), ("/Music/song.mp3", 5_000, 5),
                            ("/Photos/a.jpg", 100, 6), ("/backup.zip", 60_000_000, 500)]:
        seafile.files[("mine", path)] = FakeFile(b"x" * min(size, 10), now - age * 86400)
        seafile.files[("mine", path)].data = b"x"
    seafile.files[("team", "/Shared/minutes.docx")] = FakeFile(b"x", now - 86400)
    seafile.files[("vault", "/secret.pdf")] = FakeFile(b"x", now)
    # The fake reports len(data) as size; set real sizes on the index after the crawl.
    with SeafileClient(token) as sf:
        crawl_user(conn, uid, sf)
    sizes = {"/Docs/Plan.pdf": 1000, "/Docs/Budget.xlsx": 2000, "/Videos/holiday.mp4": 80_000_000,
             "/backup.zip": 60_000_000, "/Music/song.mp3": 5_000}
    for p, s in sizes.items():
        conn.execute("UPDATE files SET size = ? WHERE path = ?", (s, p))
    return h, uid


def test_files_index_and_endpoints(client, seafile, conn):
    h, uid = _crawl_files(client, seafile, conn)
    paths = {r["path"] for r in conn.execute("SELECT path FROM files")}
    assert "/secret.pdf" not in paths  # vault never indexed
    assert len(paths) == 8
    assert client.get("/memories/v1/files/counts", headers=h).json() == {"video": 1, "document": 4, "other": 3}
    recent = client.get("/memories/v1/files/recent", headers=h).json()["items"]
    assert recent[0]["name"] == "Plan.pdf" or recent[0]["name"] == "minutes.docx"
    f = recent[0]
    assert {"repo_id", "path", "name", "is_dir", "size", "mtime", "library"} <= set(f) and f["is_dir"] is False
    docs = client.get("/memories/v1/files?type=document&sub=pdf", headers=h).json()
    assert [x["name"] for x in docs["items"]] == ["Plan.pdf"]
    page = client.get("/memories/v1/files?type=document&limit=2", headers=h).json()
    page2 = client.get(f"/memories/v1/files?type=document&limit=2&cursor={page['next_cursor']}", headers=h).json()
    assert len(page["items"]) == 2 and len(page2["items"]) == 2 and page2["next_cursor"] is None
    assert [x["name"] for x in client.get("/memories/v1/files/search?q=budget", headers=h).json()["items"]] == ["Budget.xlsx"]
    assert [x["name"] for x in client.get("/memories/v1/files/search?q=docs plan", headers=h).json()["items"]] == ["Plan.pdf"]
    assert files_mod.classify("Report.PPTX") == ("pptx", "document", "powerpoint")


def test_file_suggestions(client, seafile, conn):
    h, uid = _crawl_files(client, seafile, conn)

    def cards(view):
        return {c["id"]: c for c in client.get(f"/memories/v1/suggestions?view={view}", headers=h).json()["suggestions"]}

    home = cards("files_home")
    assert {"f-left", "f-big"} <= set(home)
    assert [f["name"] for f in home["f-big"]["files"]] == ["holiday.mp4", "backup.zip"]
    assert home["f-left"]["icon"] == "history"
    assert [f["name"] for f in cards("shared")["f-shared-week"]["files"]] == ["minutes.docx"]
    assert "f-old" in cards("my_files")
    assert [f["name"] for f in cards("type_video")["t-new-video"]["files"]] == ["holiday.mp4"]
    assert cards("offline")["f-offline"]["files"]
    # Picks are cached as ids: a file that is gone drops out, and an empty card is hidden.
    conn.execute("DELETE FROM files WHERE name = 'holiday.mp4'")
    assert "t-new-video" not in cards("type_video")
    assert client.get("/memories/v1/suggestions?view=nope", headers=h).status_code == 400


def test_photo_suggestions_and_isolation(client, seafile, conn):
    _, h, uid = _user(client, seafile)
    ids = []
    for i in range(12):
        mid = add_media(conn, uid, f"2025-0{1 + i % 9}-1{i % 9}T1{i % 9}:00:00", phash=i * 7919,
                        place="Maputo, Mozambique")
        _tag(conn, mid, "beach" if i % 2 else "food")
        ids.append(mid)
    gallery = {c["id"]: c for c in client.get("/memories/v1/suggestions?view=gallery", headers=h).json()["suggestions"]}
    assert gallery["tag-beach"]["icon"] == "beach" and len(gallery["tag-beach"]["media"]) == 6
    assert MEDIA_KEYS <= set(gallery["tag-beach"]["media"][0])
    moments = client.get("/memories/v1/suggestions?view=moments", headers=h).json()["suggestions"]
    assert any(c["id"] == "best-2025" for c in moments) or moments == []
    assert client.get("/memories/v1/suggestions?view=map", headers=h).json()["suggestions"][0]["title"] == "Maputo"
    fav = client.get(f"/memories/v1/suggestions?view=favourites&favourites={ids[0]}", headers=h).json()["suggestions"]
    assert fav and ids[0] not in [m["id"] for m in fav[0]["media"]]
    # Another user gets nothing from ana's library.
    _, hb, _ = _user(client, seafile, "ben")
    for view in ("gallery", "map", "moments", "favourites"):
        assert client.get(f"/memories/v1/suggestions?view={view}", headers=hb).json()["suggestions"] == []
    assert client.get("/memories/v1/albums", headers=hb).json()["albums"] == []
    assert client.get("/memories/v1/places", headers=hb).json()["places"] == []


def test_tags_list_items_and_search(client, seafile, conn):
    from memories import taglist

    _, h, uid = _user(client, seafile)
    assert client.get("/memories/v1/tags", headers=h).json() == {"items": []}  # no Phase 3 yet

    beach = [add_media(conn, uid, f"2024-0{1 + i}-01T10:00:00") for i in range(5)]
    for mid in beach:
        _tag(conn, mid, "beach")
    for mid in beach[:3]:
        _tag(conn, mid, "food", 0.6)
    for mid in beach[:2]:
        _tag(conn, mid, "sunset")  # 2 photos: not enough for a chip
    _tag(conn, beach[3], "car", 0.4)  # below the confidence threshold
    for mid in beach[:4]:
        _tag(conn, mid, "screenshot")  # the app computes this chip itself
    other_token, ho, other = _user(client, seafile, "ben")
    for i in range(4):
        _tag(conn, add_media(conn, other, f"2024-02-0{1 + i}T10:00:00"), "mountain")
    taglist.recompute(conn, uid)  # the worker does this after indexing

    items = client.get("/memories/v1/tags", headers=h).json()["items"]
    assert [(t["id"], t["label"], t["count"]) for t in items] == [("beach", "Beach", 5), ("food", "Food", 3)]
    assert MEDIA_KEYS <= set(items[0]["cover"])
    assert len(client.get("/memories/v1/tags?limit=1", headers=h).json()["items"]) == 1

    page = client.get("/memories/v1/tags/beach/items?limit=3", headers=h).json()
    assert [m["id"] for m in page["items"]] == beach[::-1][:3] and page["next_cursor"]
    rest = client.get(f"/memories/v1/tags/beach/items?limit=3&cursor={page['next_cursor']}", headers=h).json()
    assert [m["id"] for m in rest["items"]] == beach[::-1][3:] and rest["next_cursor"] is None
    assert client.get("/memories/v1/tags/sea/items", headers=h).json()["items"]  # synonym of beach
    for unknown in ("sunset", "mountain", "nope"):  # too few, another user's, no such label
        assert client.get(f"/memories/v1/tags/{unknown}/items", headers=h).status_code == 404

    res = client.get("/memories/v1/search?q=Beach", headers=h).json()
    assert res["mode"] == "tag" and {m["id"] for m in res["items"]} == set(beach)

    # Deleted photos: the count drops and the chip disappears below 3.
    conn.execute(f"UPDATE media SET status = 'missing' WHERE id IN ({beach[0]}, {beach[1]}, {beach[2]})")
    taglist.recompute(conn, uid)
    items = client.get("/memories/v1/tags", headers=h).json()["items"]
    assert [(t["id"], t["count"]) for t in items] == []


def test_generic_labels_are_not_chips(conn):
    from memories import taglist
    from helpers import add_user

    u = add_user(conn, "a@x")
    for i in range(60):
        mid = add_media(conn, u, f"2024-01-01T10:{i:02d}:00")
        _tag(conn, mid, "nature")  # on every photo: filters nothing
        if i < 10:
            _tag(conn, mid, "beach")
    taglist.recompute(conn, u)
    assert [t["id"] for t in taglist.tag_list(conn, u)] == ["beach"]
