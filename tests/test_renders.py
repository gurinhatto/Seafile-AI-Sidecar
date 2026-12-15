"""Story videos: a requested render starts at once in its own process, whatever else is queued."""

import json

from helpers import add_media


def _story(conn, uid, sid, media_id):
    conn.execute(
        "INSERT INTO stories (id, user_id, for_date, type, title, items, created_at) VALUES (?, ?, '2026-12-15', 'best_of', 'T', ?, 0)",
        (sid, uid, json.dumps([{"media_id": media_id, "duration": 3}])),
    )


def _request(conn, uid, sid, at):
    conn.execute("INSERT INTO story_renders (story_id, user_id, status, requested_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
                 (sid, uid, at, at))


def _worker(conn, monkeypatch, started):
    from memories import worker as worker_mod
    from memories.config import get_settings

    class FakeProc:
        def __init__(self, cmd, **kw):
            started.append(cmd)
            self.rc = None

        def poll(self):
            return self.rc

    monkeypatch.setattr(worker_mod.subprocess, "Popen", FakeProc)
    w = worker_mod.Worker.__new__(worker_mod.Worker)
    w.settings, w.conn, w.stop = get_settings(), conn, False
    w.music_proc = w.render_proc = w.render_story = None
    w.render_started = 0.0
    return w


def test_render_starts_at_once_one_at_a_time(client, seafile, conn, monkeypatch, caplog):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    mid = add_media(conn, uid, "2024-01-01T10:00:00")
    for sid in ("s1", "s2"):
        _story(conn, uid, sid, mid)
    _request(conn, uid, "s1", 100)
    _request(conn, uid, "s2", 200)
    # AI work is queued and the board is busy: the render still starts.
    from memories.ai import jobs
    monkeypatch.setattr(jobs, "is_idle", lambda *_: False)
    started = []
    w = _worker(conn, monkeypatch, started)
    caplog.set_level("INFO", logger="memories.worker")

    assert w.render_step()
    assert started == [w.render_command("s1")] and started[0][-2:] == ["render", "s1"]
    assert "story video s1: started (1 more waiting)" in caplog.text
    # While s1 runs: one at a time, and the app sees where s2 is in the queue.
    assert not w.render_step() and len(started) == 1
    r = client.get("/memories/v1/stories/s1/video", headers=h)
    assert r.status_code == 202 and r.json()["status"] == "running" and r.json()["queued"] == 0
    r = client.get("/memories/v1/stories/s2/video", headers=h)
    assert r.status_code == 202 and r.json() == {"status": "pending", "queued": 1, "detail": "pending"}

    # s1's process writes its result and ends: the next one starts in the same pass.
    conn.execute("UPDATE story_renders SET status = 'done', path = '/x.mp4' WHERE story_id = 's1'")
    w.render_proc.rc = 0
    assert w.render_step() and started[-1][-1] == "s2"
    assert "story video s1: done in" in caplog.text

    # s2's process dies without a result: the request is marked as failed, not left running.
    w.render_proc.rc = -9
    assert w.render_step()
    row = conn.execute("SELECT status, error FROM story_renders WHERE story_id = 's2'").fetchone()
    assert row["status"] == "error" and "code -9" in row["error"]
    assert client.get("/memories/v1/stories/s2/video", headers=h).status_code == 409
    assert not w.render_step()  # nothing left


def test_render_command_records_errors(env, conn):
    from helpers import add_user

    from memories.config import get_settings
    from memories.stories.render import run_render

    uid = add_user(conn, "a@x")
    _story(conn, uid, "s1", add_media(conn, uid, "2024-01-01T10:00:00"))
    _request(conn, uid, "s1", 1)
    assert run_render(conn, get_settings(), "s1") == "error"  # the photo has no thumbnail
    assert conn.execute("SELECT status FROM story_renders").fetchone()[0] == "error"
