"""Crawl + index against the fake Seafile, then read back through the API."""

from conftest import FakeFile, jpeg_bytes

from memories.config import get_settings
from memories.indexer.crawler import crawl_user
from memories.indexer.geo import Geocoder
from memories.indexer.process import index_one
from memories.seafile import SeafileClient


def _login(client, seafile, user, email):
    token = seafile.add_user(user, "pw", email)
    client.get("/memories/v1/auth/me", headers={"Authorization": f"Token {token}"})
    return token


def _index_all(conn, token, user_id):
    geo = Geocoder(get_settings().geonames_dir)
    with SeafileClient(token) as sf:
        stats = crawl_user(conn, user_id, sf)
        for row in conn.execute("SELECT * FROM media WHERE status = 'new' AND user_id = ?", (user_id,)).fetchall():
            index_one(conn, row, sf, get_settings(), geo)
    return stats


def _uid(conn, email):
    return conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]


def test_crawl_index_and_isolation(client, seafile, conn, fake_exiftool):
    ta = _login(client, seafile, "ana", "ana@example.com")
    tb = _login(client, seafile, "ben", "ben@example.com")
    seafile.add_repo("ana@example.com", "r-ana", "Photos")
    seafile.add_repo("ana@example.com", "r-secret", "Vault", encrypted=True)
    seafile.add_repo("ben@example.com", "r-ben", "Ben photos")
    a1, a2 = jpeg_bytes((10, 20, 30)), jpeg_bytes((200, 20, 30), size=(800, 600))
    seafile.files[("r-ana", "/2024/IMG_20240315_140211.jpg")] = FakeFile(a1, 1_710_000_000)
    seafile.files[("r-ana", "/2024/beach.jpg")] = FakeFile(a2, 1_710_000_000)
    seafile.files[("r-ana", "/notes.pdf")] = FakeFile(b"%PDF", 1_710_000_000)
    seafile.files[("r-ben", "/b.jpg")] = FakeFile(jpeg_bytes((1, 2, 3), size=(320, 240)), 1_600_000_000)
    seafile.files[("r-secret", "/hidden.jpg")] = FakeFile(jpeg_bytes(), 1)
    fake_exiftool[len(a2)] = {"EXIF:DateTimeOriginal": "2023:12:10 09:00:00", "EXIF:Model": "Pixel 7"}

    stats = _index_all(conn, ta, _uid(conn, "ana@example.com"))
    assert stats.added == 2 and stats.repos_skipped_encrypted == 1
    _index_all(conn, tb, _uid(conn, "ben@example.com"))

    rows = {r["path"]: r for r in conn.execute("SELECT * FROM media")}
    assert set(rows) == {"/2024/IMG_20240315_140211.jpg", "/2024/beach.jpg", "/b.jpg"}
    assert all(r["status"] == "indexed" for r in rows.values())
    assert rows["/2024/IMG_20240315_140211.jpg"]["date_source"] == "filename"
    assert rows["/2024/beach.jpg"]["date_source"] == "exif"
    assert rows["/2024/beach.jpg"]["width"] == 800
    assert rows["/b.jpg"]["date_source"] == "mtime"

    ha = {"Authorization": f"Token {ta}"}
    hb = {"Authorization": f"Token {tb}"}
    days = client.get("/memories/v1/timeline", headers=ha).json()["days"]
    ids_a = [i["id"] for d in days for i in d["items"]]
    assert len(ids_a) == 2
    ids_b = [i["id"] for d in client.get("/memories/v1/timeline", headers=hb).json()["days"] for i in d["items"]]
    assert len(ids_b) == 1 and not set(ids_a) & set(ids_b)

    # User B can never read user A's media, thumbnails or originals.
    for mid in ids_a:
        assert client.get(f"/memories/v1/media/{mid}", headers=hb).status_code == 404
        assert client.get(f"/memories/v1/media/{mid}/thumb", headers=hb).status_code == 404
        assert client.get(f"/memories/v1/media/{mid}/original", headers=hb, follow_redirects=False).status_code == 404
        assert client.get(f"/memories/v1/media/{mid}/thumb?size=1024", headers=ha).status_code == 200
    r = client.get(f"/memories/v1/media/{ids_a[0]}/original", headers=ha, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("http://seafile.test/seafhttp/")

    years = client.get("/memories/v1/years", headers=ha).json()["years"]
    assert {y["year"] for y in years} == {2023, 2024}
    on_day = client.get("/memories/v1/on-this-day?date=2026-12-10", headers=ha).json()
    assert list(on_day["years"]) == ["2023"]


def test_change_detection_moves_and_duplicates(client, seafile, conn, fake_exiftool):
    ta = _login(client, seafile, "ana", "ana@example.com")
    uid = _uid(conn, "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Photos", head="c1")
    data = jpeg_bytes((5, 5, 5))
    seafile.files[("r1", "/a.jpg")] = FakeFile(data, 100)
    _index_all(conn, ta, uid)
    original_id = conn.execute("SELECT id FROM media").fetchone()["id"]

    # Same head commit: the library is not walked again.
    calls = len(seafile.calls)
    with SeafileClient(ta) as sf:
        assert crawl_user(conn, uid, sf).repos_walked == 0
    assert all("/dir/" not in c for c in seafile.calls[calls:])

    # Rename: the old row goes missing, then is reused with the new path (keeps its id).
    del seafile.files[("r1", "/a.jpg")]
    seafile.files[("r1", "/renamed.jpg")] = FakeFile(data, 100)
    seafile.set_head("r1", "c2")
    _index_all(conn, ta, uid)
    rows = conn.execute("SELECT id, path, status FROM media").fetchall()
    assert [(r["id"], r["path"], r["status"]) for r in rows] == [(original_id, "/renamed.jpg", "indexed")]

    # Exact duplicate in another folder: indexed but hidden from the timeline.
    seafile.files[("r1", "/copy/renamed.jpg")] = FakeFile(data, 200)
    seafile.set_head("r1", "c3")
    _index_all(conn, ta, uid)
    dup = conn.execute("SELECT dup_of FROM media WHERE path = '/copy/renamed.jpg'").fetchone()
    assert dup["dup_of"] == original_id
    days = client.get("/memories/v1/timeline", headers={"Authorization": f"Token {ta}"}).json()["days"]
    assert sum(len(d["items"]) for d in days) == 1


def test_revoked_token_during_crawl_pauses_user(client, seafile, conn, fake_exiftool):
    from memories.worker import Worker

    ta = _login(client, seafile, "ana", "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Photos")
    del seafile.tokens[ta]
    w = Worker()
    w.crawl_if_due()
    row = w.conn.execute("SELECT needs_login, token_enc FROM users").fetchone()
    assert row["needs_login"] == 1 and row["token_enc"] is None


def test_worker_indexes_and_resumes(client, seafile, conn, fake_exiftool):
    from memories.worker import Worker

    ta = _login(client, seafile, "ana", "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Photos")
    for i in range(3):
        seafile.files[("r1", f"/p{i}.jpg")] = FakeFile(jpeg_bytes((i * 40, 0, 0)), 100 + i)
    w = Worker()
    assert w.crawl_if_due()
    while w.index_batch(limit=2):
        pass
    assert conn.execute("SELECT COUNT(*) FROM media WHERE status = 'indexed'").fetchone()[0] == 3
    # AI jobs were queued for each unique photo; none run because no models are installed.
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'pending'").fetchone()[0] == 12  # embed, faces, aesthetic, ocr
    assert w.models.enabled_stages() == []
