"""The OneDrive import: the login, batches, byte-exact copies with their dates, pause, resume,
cancel, and the admin endpoints. rclone runs for real against a local folder standing in for
OneDrive (an rclone alias remote); Seafile and Microsoft are fakes."""

import json
import os
import shutil
import sys
import time

import httpx
import pytest

from memories import importer
from memories.db import kv_get, now

pytestmark = pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone not installed")

RCLONE_OUTPUT = """
Paste the following into your remote machine --->
{"access_token":"EwB4A-access","token_type":"Bearer","refresh_token":"M.C5-refresh","expiry":"2026-12-18T19:00:00Z"}
<---End paste
"""


@pytest.fixture
def setup(env, seafile, monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_EMAILS", "ana@example.com")
    monkeypatch.setenv("IMPORT_DIR", str(tmp_path / "import"))
    monkeypatch.setenv("IMPORT_RESERVE_GB", "0")
    from memories import config

    config.reset_settings()
    (tmp_path / "import").mkdir()
    src = tmp_path / "onedrive"
    files = {
        "2019/Bilene/IMG_0001.jpg": (os.urandom(300_000), 1546344000),        # 2019-01-01 12:00 UTC
        "2019/Bilene/IMG_0002.jpg": (os.urandom(200_000), 1546430400),
        "Camera Roll/Screenshot 1; it's #2 100% ção.png": (os.urandom(150_000), 1600000000),
        "Camera Roll/notes.txt": (b"not a photo", 1600000100),
        "desktop.ini": (b"[x]", 1600000200),
    }
    for rel, (data, mtime) in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (mtime, mtime))
    from fastapi.testclient import TestClient

    from memories.api.app import create_app

    client = TestClient(create_app())
    token = seafile.add_user("ana", "pw", "ana@example.com")
    seafile.add_repo("ana@example.com", "lib1", "Photos")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    yield {"client": client, "h": h, "uid": uid, "src": src, "files": files}
    config.reset_settings()


def _connect_local(conn, src):
    """OneDrive stand-in: an rclone alias of a local folder, stored like the real config."""
    importer._store_config(conn, f"[onedrive]\ntype = alias\nremote = {src}\n")
    conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (importer.KV_ACCOUNT, json.dumps({"name": "Ana"})))


def _start(s, conn, **body):
    _connect_local(conn, s["src"])
    r = s["client"].post("/memories/v1/admin/import/runs", headers=s["h"], json={"repo_id": "lib1", "target": "/OneDrive",
                                                                                 "wait_index": False} | body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _run(run_id):
    return importer.Importer(run_id).main()


def test_connect_checks_the_login_with_microsoft_and_keeps_it_encrypted(setup, conn, monkeypatch):
    seen = {}

    def graph(request):
        seen["auth"] = request.headers["Authorization"]
        if request.headers["Authorization"] != "Bearer EwB4A-access":
            return httpx.Response(401)
        return httpx.Response(200, json={"id": "abc123", "driveType": "personal",
                                         "owner": {"user": {"displayName": "Ana"}}, "quota": {"used": 5, "total": 10}})

    monkeypatch.setattr(importer, "_graph_transport", httpx.MockTransport(graph))
    c, h = setup["client"], setup["h"]
    r = c.post("/memories/v1/admin/import/onedrive", headers=h, json={"text": RCLONE_OUTPUT})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Ana" and r.json()["drive_type"] == "personal"
    stored = kv_get(conn, importer.KV_CONFIG)
    assert "refresh" not in stored and "abc123" not in stored        # encrypted at rest
    with importer.rclone_config(conn) as cfg:
        text = cfg.read_text()
        assert oct(cfg.stat().st_mode & 0o777) == "0o600"
        assert "drive_id = abc123" in text and "M.C5-refresh" in text and "type = onedrive" in text
    assert not cfg.exists()                                         # gone once rclone is done
    assert c.get("/memories/v1/admin/import", headers=h).json()["account"]["name"] == "Ana"

    bad = RCLONE_OUTPUT.replace("EwB4A-access", "expired")
    r = c.post("/memories/v1/admin/import/onedrive", headers=h, json={"text": bad})
    assert r.status_code == 400 and "rclone authorize" in r.json()["detail"]
    r = c.post("/memories/v1/admin/import/onedrive", headers=h, json={"text": "hello"})
    assert r.status_code == 400 and "access_token" in r.json()["detail"]

    assert c.delete("/memories/v1/admin/import/onedrive", headers=h).status_code == 200
    assert c.get("/memories/v1/admin/import", headers=h).json()["account"] is None


def test_a_run_copies_every_file_byte_for_byte_with_its_date(setup, conn, seafile):
    rid = _start(setup, conn)
    assert _run(rid) == 0
    run = importer.run_detail(conn, rid)
    assert run["status"] == "done" and run["files"] == 4 and run["counts"] == {"uploaded": 4}   # desktop.ini left out
    for rel, (data, mtime) in setup["files"].items():
        if rel == "desktop.ini":
            assert ("lib1", f"/OneDrive/{rel}") not in seafile.files
            continue
        f = seafile.files[("lib1", f"/OneDrive/{rel}")]
        assert f.data == data and f.mtime == mtime, rel
    assert not (importer.get_settings().import_dir / f"run-{rid}").exists()   # staging cleaned up
    assert any("all batches done" in e["msg"] for e in run["log"])


def test_batches_stay_under_the_size_and_only_media_skips_other_files(setup, conn, seafile):
    rid = _start(setup, conn, only_media=True)
    conn.execute("UPDATE import_runs SET batch_bytes = 400000 WHERE id = ?", (rid,))
    assert _run(rid) == 0
    batches = importer.run_detail(conn, rid)["batches"]
    assert [b["files"] for b in batches] == [1, 2]             # 300 KB alone; 200 KB + 150 KB fit in 400 KB
    assert all(b["bytes"] <= 400000 and b["status"] == "done" for b in batches)
    assert ("lib1", "/OneDrive/Camera Roll/notes.txt") not in seafile.files


def test_pause_after_a_batch_then_resume(setup, conn, seafile):
    rid = _start(setup, conn)
    conn.execute("UPDATE import_runs SET batch_bytes = 400000 WHERE id = ?", (rid,))
    importer.run_action(conn, rid, "pause_after_batch", 1)
    assert _run(rid) == 0
    run = importer.run_detail(conn, rid)
    assert run["status"] == "paused" and [b["status"] for b in run["batches"]][:2] == ["done", "planned"]
    importer.run_action(conn, rid, "resume", 1)
    assert _run(rid) == 0
    assert importer.run_detail(conn, rid)["status"] == "done"
    assert seafile.uploads == 4                                # nothing sent twice


def test_seafile_without_dates_stops_after_the_first_file(setup, conn, seafile):
    seafile.keep_upload_dates = False
    rid = _start(setup, conn)
    assert _run(rid) == 1
    run = importer.run_detail(conn, rid)
    assert run["status"] == "paused" and "did not keep the file's date" in run["error"]
    assert seafile.uploads == 1
    importer.run_action(conn, rid, "allow_new_dates", 1)
    assert _run(rid) == 0
    assert importer.run_detail(conn, rid)["status"] == "done" and seafile.uploads == 4


def test_files_already_in_the_library_are_not_sent_again(setup, conn, seafile):
    from conftest import FakeFile

    data, mtime = setup["files"]["2019/Bilene/IMG_0001.jpg"]
    seafile.files[("lib1", "/OneDrive/2019/Bilene/IMG_0001.jpg")] = FakeFile(data, mtime)
    seafile.files[("lib1", "/OneDrive/2019/Bilene/IMG_0002.jpg")] = FakeFile(b"something else", mtime)
    rid = _start(setup, conn)
    assert _run(rid) == 1                                       # one clash: stop and say so
    run = importer.run_detail(conn, rid)
    assert run["counts"] == {"uploaded": 3, "error": 1} and "different file" in run["failed"][0]["error"]
    assert seafile.uploads == 2
    assert run["batches"][0]["status"] == "error" and (importer.get_settings().import_dir / f"run-{rid}/staging").exists()
    importer.run_action(conn, rid, "skip_failed", 1)
    assert _run(rid) == 0
    run = importer.run_detail(conn, rid)
    assert run["status"] == "done" and run["counts"] == {"uploaded": 3, "skipped": 1}
    assert seafile.files[("lib1", "/OneDrive/2019/Bilene/IMG_0002.jpg")].data == b"something else"   # never replaced


def test_cancel_and_not_enough_space(setup, conn, seafile, monkeypatch):
    monkeypatch.setenv("IMPORT_RESERVE_GB", "100000")
    from memories import config

    config.reset_settings()
    rid = _start(setup, conn)
    assert _run(rid) == 1
    run = importer.run_detail(conn, rid)
    assert run["status"] == "paused" and "free on the staging disk" in run["error"] and seafile.uploads == 0
    importer.run_action(conn, rid, "cancel", 1)
    assert _run(rid) == 0
    assert importer.run_detail(conn, rid)["status"] == "cancelled"
    assert setup["client"].post(f"/memories/v1/admin/import/runs/{rid}", headers=setup["h"],
                                json={"action": "resume"}).status_code == 400


def test_waits_until_the_batch_is_indexed(setup, conn, seafile, monkeypatch):
    rid = _start(setup, conn, wait_index=True)
    sleeps = []

    def fake_sleep(s):
        sleeps.append(s)
        conn.execute("DELETE FROM crawl_requests")              # the worker scanned and indexed

    monkeypatch.setattr(importer.time, "sleep", fake_sleep)
    assert _run(rid) == 0
    assert sleeps and importer.run_detail(conn, rid)["status"] == "done"


def test_one_import_at_a_time_and_only_for_admins(setup, conn, seafile):
    c, h = setup["client"], setup["h"]
    _start(setup, conn)
    r = c.post("/memories/v1/admin/import/runs", headers=h, json={"repo_id": "lib1"})
    assert r.status_code == 400 and "another import" in r.json()["detail"]
    ben = {"Authorization": f"Token {seafile.add_user('ben', 'pw', 'ben@example.com')}"}
    c.get("/memories/v1/auth/me", headers=ben)
    assert c.get("/memories/v1/admin/import", headers=ben).status_code == 403
    assert [x["name"] for x in c.get("/memories/v1/admin/import/libraries", headers=h).json()["libraries"]] == ["Photos"]
    d = c.get("/memories/v1/admin/import/onedrive/folders", headers=h, params={"path": "2019"}).json()
    assert d["folders"] == [{"name": "Bilene", "path": "2019/Bilene"}]


def test_a_new_library_is_created(setup, conn, seafile):
    _connect_local(conn, setup["src"])
    r = setup["client"].post("/memories/v1/admin/import/runs", headers=setup["h"],
                             json={"new_library": "From OneDrive", "wait_index": False, "source": "2019"})
    rid = r.json()["id"]
    assert _run(rid) == 0
    repo = [x for x in seafile.repos["ana@example.com"] if x["name"] == "From OneDrive"][0]
    assert ("%s" % repo["id"], "/Bilene/IMG_0001.jpg") in seafile.files


def test_worker_starts_the_import_process(setup, conn, monkeypatch):
    from memories.worker import Worker

    w = Worker.__new__(Worker)
    w.conn, w.import_proc, w.import_run, w.import_not_before = conn, None, None, 0.0
    monkeypatch.setattr(Worker, "import_command", lambda self, rid: [sys.executable, "-c", "pass"])
    w.import_step()
    assert w.import_proc is None                                # nothing to do yet
    rid = _start(setup, conn)
    w.import_step()
    assert w.import_run == rid
    w.import_proc.wait()
    w.import_step()                                             # finished: forgotten
    assert w.import_proc is None
    conn.execute("UPDATE import_runs SET want = 'pause' WHERE id = ?", (rid,))
    w.import_step()
    assert w.import_run == rid                                  # a pause asked for is carried out by the process
    w.import_proc.wait()
    w.import_step()
    conn.execute("UPDATE import_runs SET status = 'paused', want = 'pause' WHERE id = ?", (rid,))
    w.import_step()
    assert w.import_proc is None                                # paused: left alone
    conn.execute("UPDATE import_runs SET want = 'cancel' WHERE id = ?", (rid,))
    w.import_step()
    assert w.import_run == rid                                  # a cancel is carried out by the process
    w.import_proc.wait()


def test_a_pause_before_the_process_started_settles(setup, conn):
    rid = _start(setup, conn)
    importer.run_action(conn, rid, "pause", 1)
    assert _run(rid) == 0
    assert importer.run_detail(conn, rid)["status"] == "paused"
    importer.run_action(conn, rid, "resume", 1)
    assert _run(rid) == 0
    assert importer.run_detail(conn, rid)["status"] == "done"


def test_the_personal_vault_is_left_out(setup, conn, seafile):
    vault = setup["src"] / "Cofre Pessoal"
    vault.mkdir()
    (vault / "passport.jpg").write_bytes(b"secret")
    _connect_local(conn, setup["src"])
    names = [f["name"] for f in importer.folders(conn, "")]
    assert "Cofre Pessoal" not in names and "2019" in names
    rid = _start(setup, conn)
    assert _run(rid) == 0
    assert not any("Cofre Pessoal" in p for (_, p) in seafile.files)
    assert importer.run_detail(conn, rid)["files"] == 4


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_folders_onedrive_will_not_list_are_named_and_can_be_left_out(setup, conn, seafile):
    bad = setup["src"] / "Shared [old]"
    bad.mkdir()
    (bad / "IMG_9.jpg").write_bytes(b"x" * 100)
    bad.chmod(0)
    try:
        rid = _start(setup, conn)
        _run(rid)
        d = importer.run_detail(conn, rid)
        assert d["status"] == "paused" and d["unreadable"] == ["Shared [old]"]
        assert "“Shared [old]”" in d["error"] and not seafile.files
        importer.run_action(conn, rid, "skip_unreadable", setup["uid"])
        bad.chmod(0o755)                    # readable now, yet left out as asked
        assert _run(rid) == 0
        d = importer.run_detail(conn, rid)
        assert d["status"] == "done" and d["skip_folders"] == ["Shared [old]"] and d["unreadable"] == []
        assert d["files"] == 4 and not any("Shared" in p for (_, p) in seafile.files)
        with pytest.raises(importer.Problem):
            importer.run_action(conn, rid, "skip_unreadable", setup["uid"])
    finally:
        bad.chmod(0o755)


def test_a_drive_that_cannot_be_listed_at_all_stops_with_the_reason(setup, conn, seafile):
    rid = _start(setup, conn)
    importer._store_config(conn, f"[onedrive]\ntype = alias\nremote = {setup['src'] / 'missing'}\n")
    _run(rid)
    d = importer.run_detail(conn, rid)
    assert d["status"] in ("paused", "error") and d["unreadable"] == [] and "could not be listed" in d["error"]


def test_rclone_error_prefers_the_reason_over_the_summary():
    err = ("2026/12/18 16:19:31 ERROR : Shared/Trip: error listing: couldn't list files: invalidRequest: ObjectHandle is Invalid\n"
           "2026/12/18 16:19:31 NOTICE: Failed to lsjson with 1 errors: last error was: ...\n")
    assert importer._rclone_error(err).startswith("Shared/Trip: error listing")
    assert importer.failed_folders(err) == ["Shared/Trip"]


def test_uploads_run_several_at_a_time_and_a_new_folder_is_made_by_one(setup, conn, seafile, monkeypatch):
    import threading
    import time as _time

    from memories.seafile import SeafileClient

    for i in range(24):
        p = setup["src"] / ("Trips" if i < 12 else "Trips/Beach") / f"IMG_{i:03}.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(os.urandom(5_000 + i))
        os.utime(p, (1500000000 + i, 1500000000 + i))
    lock, now, most, first_in = threading.Lock(), [0], [0], {}
    real = SeafileClient.upload_file

    def counted(self, link, local, folder, mtime):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
            if folder not in first_in:
                first_in[folder] = now[0]          # how many uploads ran when the folder's first file went
        _time.sleep(0.02)
        try:
            return real(self, link, local, folder, mtime)
        finally:
            with lock:
                now[0] -= 1

    monkeypatch.setattr(SeafileClient, "upload_file", counted)
    rid = _start(setup, conn)
    assert _run(rid) == 0
    run = importer.run_detail(conn, rid)
    assert run["status"] == "done" and run["counts"] == {"uploaded": 28}
    assert most[0] > 1 and all(v == 1 for v in first_in.values())
    for i in range(24):
        rel = ("Trips" if i < 12 else "Trips/Beach") + f"/IMG_{i:03}.jpg"
        f = seafile.files[("lib1", f"/OneDrive/{rel}")]
        assert f.data == (setup["src"] / rel).read_bytes() and f.mtime == 1500000000 + i


def test_a_pause_during_parallel_uploads_keeps_what_got_in(setup, conn, seafile, monkeypatch):
    from memories.seafile import SeafileClient

    for i in range(20):
        p = setup["src"] / "Many" / f"IMG_{i:03}.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(os.urandom(4_000))
    real, calls = SeafileClient.upload_file, [0]

    def pausing(self, link, local, folder, mtime):
        calls[0] += 1
        if calls[0] == 8:
            c = importer.connect()
            c.execute("UPDATE import_runs SET want = 'pause'")
            c.close()
        return real(self, link, local, folder, mtime)

    monkeypatch.setattr(SeafileClient, "upload_file", pausing)
    rid = _start(setup, conn)
    _run(rid)
    run = importer.run_detail(conn, rid)
    assert run["status"] == "paused"
    sent = sum(1 for (_, p) in seafile.files if p.startswith("/OneDrive/Many/"))
    assert 0 < sent < 20
    monkeypatch.setattr(SeafileClient, "upload_file", real)
    importer.run_action(conn, rid, "resume", setup["uid"])
    assert _run(rid) == 0
    run = importer.run_detail(conn, rid)
    assert run["status"] == "done" and run["counts"] == {"uploaded": 24}
    assert sum(1 for (_, p) in seafile.files if p.startswith("/OneDrive/Many/")) == 20
    assert not any("(1)" in p for (_, p) in seafile.files)
