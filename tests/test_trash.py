"""The apps' recycle bin (/.orangedrive-trash/) is never indexed."""

from conftest import FakeFile, jpeg_bytes
from test_indexing import _index_all, _login, _uid

from memories import trash

BIN = "/.orangedrive-trash/1765000000000~%2Fholiday"


def _timeline_ids(client, token):
    page = client.get("/memories/v1/timeline", headers={"Authorization": f"Token {token}"}).json()
    return [m["id"] for m in page["items"]]


def _move(seafile, src, dst, head):
    seafile.files[("r1", dst)] = seafile.files.pop(("r1", src))
    seafile.set_head("r1", head)


def test_trashed_photo_leaves_everything_and_comes_back(client, seafile, conn, fake_exiftool):
    token = _login(client, seafile, "ana", "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Photos")
    seafile.files[("r1", "/holiday/beach.jpg")] = FakeFile(jpeg_bytes(noise_seed=1), 100)
    seafile.files[("r1", "/holiday/notes.pdf")] = FakeFile(b"%PDF-1.4", 100)
    # Already in the bin when the service first sees the library: never indexed.
    seafile.files[("r1", f"{BIN}/old.jpg")] = FakeFile(jpeg_bytes(noise_seed=2), 50)
    uid = _uid(conn, "ana@example.com")
    _index_all(conn, token, uid)
    beach = conn.execute("SELECT id FROM media WHERE path = '/holiday/beach.jpg'").fetchone()["id"]
    assert [r["path"] for r in conn.execute("SELECT path FROM media")] == ["/holiday/beach.jpg"]
    assert [r["path"] for r in conn.execute("SELECT path FROM files ORDER BY path")] == ["/holiday/beach.jpg", "/holiday/notes.pdf"]
    conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, 'beach', 0.9)", (beach,))
    assert _timeline_ids(client, token) == [beach]

    # The app deletes it: moved into the bin, gone from the timeline, files and counts.
    _move(seafile, "/holiday/beach.jpg", f"{BIN}/beach.jpg", "c2")
    _move(seafile, "/holiday/notes.pdf", f"{BIN}/notes.pdf", "c3")
    _index_all(conn, token, uid)
    assert conn.execute("SELECT status FROM media WHERE id = ?", (beach,)).fetchone()["status"] == "missing"
    assert conn.execute("SELECT COUNT(*) FROM media WHERE path LIKE '/.orangedrive-trash/%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
    assert _timeline_ids(client, token) == []
    h = {"Authorization": f"Token {token}"}
    assert client.get("/memories/v1/files/counts", headers=h).json() == {"video": 0, "document": 0, "other": 0}

    # Restored: the same row comes back, tags and all, without being indexed again.
    _move(seafile, f"{BIN}/beach.jpg", "/holiday/beach.jpg", "c4")
    _index_all(conn, token, uid)
    row = conn.execute("SELECT status, dup_of FROM media WHERE id = ?", (beach,)).fetchone()
    assert (row["status"], row["dup_of"]) == ("indexed", None)
    assert _timeline_ids(client, token) == [beach]
    assert client.get(f"/memories/v1/media/{beach}", headers=h).json()["tags"] == ["beach"]


def test_copy_takes_the_place_of_a_trashed_original(client, seafile, conn, fake_exiftool):
    token = _login(client, seafile, "ana", "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Photos")
    data = jpeg_bytes(noise_seed=3)
    seafile.files[("r1", "/a.jpg")] = FakeFile(data, 100)
    uid = _uid(conn, "ana@example.com")
    _index_all(conn, token, uid)
    seafile.files[("r1", "/backup/a.jpg")] = FakeFile(data, 200)
    seafile.set_head("r1", "c2")
    _index_all(conn, token, uid)
    original, copy = (r["id"] for r in conn.execute("SELECT id FROM media ORDER BY id"))
    assert conn.execute("SELECT dup_of FROM media WHERE id = ?", (copy,)).fetchone()["dup_of"] == original

    _move(seafile, "/a.jpg", f"{BIN}/a.jpg", "c3")
    _index_all(conn, token, uid)
    assert _timeline_ids(client, token) == [copy]  # the photo is still there, as the copy
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE media_id = ?", (copy,)).fetchone()[0] > 0

    _move(seafile, f"{BIN}/a.jpg", "/a.jpg", "c4")
    _index_all(conn, token, uid)
    assert _timeline_ids(client, token) == [copy]  # restored original: one photo, not two
    assert conn.execute("SELECT dup_of FROM media WHERE id = ?", (original,)).fetchone()["dup_of"] == copy


def test_folder_names_and_purge(client, seafile, conn, monkeypatch):
    from memories.config import reset_settings
    from memories.seafile import SeafileClient

    assert trash.in_trash("/.orangedrive-trash/1~x/a.jpg") and trash.in_trash("/.orangedrive-trash")
    assert not trash.in_trash("/.orangedrive-trash-not/a.jpg") and not trash.in_trash("/photos/a.jpg")
    assert trash.folder_time("1765000000000~%2Fholiday") == 1765000000.0
    assert trash.folder_time("notes") is None and trash.folder_time("abc~x") is None

    token = _login(client, seafile, "ana", "ana@example.com")
    seafile.add_repo("ana@example.com", "r1", "Photos")
    now = 1_800_000_000.0
    old = f"/.orangedrive-trash/{int((now - 31 * 86400) * 1000)}~%2F"
    new = f"/.orangedrive-trash/{int((now - 2 * 86400) * 1000)}~%2F"
    for path in (f"{old}/a.jpg", f"{old}/sub/b.jpg", f"{new}/c.jpg", "/.orangedrive-trash/manual/d.jpg", "/keep.jpg"):
        seafile.files[("r1", path)] = FakeFile(b"x", 1)
    with SeafileClient(token) as sf:
        assert trash.purge_repo(sf, "r1", 30, now=now) == [old]
        assert trash.purge_repo(sf, "nope", 30, now=now) == []  # no bin, or no access: nothing
    assert sorted(p for _, p in seafile.files) == sorted([f"{new}/c.jpg", "/.orangedrive-trash/manual/d.jpg", "/keep.jpg"])

    # Off by default: the nightly job never writes to Seafile unless TRASH_PURGE_DAYS is set.
    from memories.worker import Worker

    w = Worker()
    assert w.settings.trash_purge_days == 0
    monkeypatch.setenv("TRASH_PURGE_DAYS", "1")
    reset_settings()
    import time

    expired = f"/.orangedrive-trash/{int((time.time() - 3 * 86400) * 1000)}~%2F"
    seafile.files[("r1", f"{expired}/e.jpg")] = FakeFile(b"x", 1)
    w = Worker()
    w.crawl_if_due()  # the worker purges the libraries it knows
    assert w.purge_trash() == 1
    assert not any(p.startswith(expired) for _, p in seafile.files) and ("r1", "/keep.jpg") in seafile.files
