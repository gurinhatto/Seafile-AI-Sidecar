"""Story videos: a requested render starts at once in its own process, whatever else is queued."""

import json
import shutil
import subprocess

import pytest
from helpers import add_media, add_user

from memories.music import catalog as cat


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
    from memories.config import get_settings
    from memories.stories.render import run_render

    uid = add_user(conn, "a@x")
    _story(conn, uid, "s1", add_media(conn, uid, "2024-01-01T10:00:00"))
    _request(conn, uid, "s1", 1)
    assert run_render(conn, get_settings(), "s1") == "error"  # the photo has no thumbnail
    assert conn.execute("SELECT status FROM story_renders").fetchone()[0] == "error"


# -- music in story videos --------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def _music(settings, tracks):
    """tracks: {id: style}; writes tiny placeholder files unless real ones exist."""
    d = settings.music_dir
    d.mkdir(parents=True, exist_ok=True)
    for tid in tracks:
        if not (d / f"{tid}.mp3").exists():
            (d / f"{tid}.mp3").write_bytes(b"x")
    cat.save(d, {"tracks": [{"id": t, "style": s} for t, s in tracks.items()]})


def _ana(client, seafile):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    return h, client.get("/memories/v1/auth/me", headers=h).json()["id"]


def test_story_music_style_and_pick(env, conn):
    from memories.config import get_settings
    from memories.stories.render import music_style

    def row(type_, title):
        return {"type": type_, "title": title}

    assert music_style(row("trip", "Lisbon")) == "journey"
    assert music_style(row("best_of", "December, shuffled")) == "playful"
    assert music_style(row("best_of", "2026, shuffled")) == "summer"
    assert music_style(row("throwback", "A shuffle through your photos")) == "party"
    assert music_style(row("on_this_day", "3 years ago")) == "memory"

    s = get_settings()
    assert cat.pick(s.music_dir, "journey") is None  # no music at all
    _music(s, {"journey-0000000a": "journey", "calm-0000000b": "calm"})
    assert cat.pick(s.music_dir, "journey") == "journey-0000000a"
    assert cat.pick(s.music_dir, "party") in ("journey-0000000a", "calm-0000000b")  # none of that style: any


def test_render_request_stores_the_song_and_redoes_silent_videos(client, seafile, conn):
    from memories.config import get_settings

    h, uid = _ana(client, seafile)
    _story(conn, uid, "s1", add_media(conn, uid, "2024-01-01T10:00:00"))
    s = get_settings()
    url = "/memories/v1/stories/s1/render"

    # An unknown or malformed song is ignored: the server will pick one.
    r = client.post(url, json={"music": "../../etc/passwd"}, headers=h)
    assert r.status_code == 202 and r.json()["music"] is None
    # Older apps send no body at all.
    assert client.post(url, headers=h).status_code == 202

    # A silent video made before there was music...
    conn.execute("UPDATE story_renders SET status = 'done', path = '/old.mp4', music = NULL")
    # ... stays as it is without redo, or while the music folder is empty.
    assert client.post(url, json={}, headers=h).json()["status"] == "done"
    assert client.post(url, json={"redo": True}, headers=h).json()["status"] == "done"
    # With songs on disk and redo: rendered again, with the song the person heard.
    _music(s, {"calm-0000000b": "calm", "best-0000000c": "best"})
    r = client.post(url, json={"music": "calm-0000000b", "redo": True}, headers=h).json()
    assert r["status"] == "pending" and r["music"] == "calm-0000000b"
    # The old video is not served while the new one is made (the app waits for the new one).
    assert client.get("/memories/v1/stories/s1/video", headers=h).status_code == 202

    # Finished with that song: the same song again changes nothing, another one redoes it.
    conn.execute("UPDATE story_renders SET status = 'done', path = '/new.mp4'")
    assert client.post(url, json={"music": "calm-0000000b", "redo": True}, headers=h).json()["status"] == "done"
    assert client.post(url, json={"redo": True}, headers=h).json()["status"] == "done"  # has a song: kept
    assert client.post(url, json={"music": "best-0000000c", "redo": True}, headers=h).json()["status"] == "pending"


@needs_ffmpeg
def test_rendered_video_has_the_song_looped_to_its_length(env, conn):
    from PIL import Image

    from memories.config import get_settings
    from memories.indexer.thumbs import thumb_path
    from memories.stories.render import run_render

    s = get_settings()
    uid = add_user(conn, "a@x")
    mids = []
    for color in ((200, 50, 50), (50, 50, 200)):
        mid = add_media(conn, uid, "2024-01-01T10:00:00")
        key = conn.execute("SELECT thumb_key FROM media WHERE id = ?", (mid,)).fetchone()[0]
        p = thumb_path(s.thumbs_dir, key, 1024)
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), color).save(p, "WEBP")
        mids.append(mid)
    conn.execute(
        "INSERT INTO stories (id, user_id, for_date, type, title, items, created_at) VALUES ('s1', ?, '2026-12-15', 'trip', 'T', ?, 0)",
        (uid, json.dumps([{"media_id": m, "duration": 1.5} for m in mids])),
    )
    # A 1 s song for a 3 s video: it loops.
    s.music_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                    "-c:a", "libmp3lame", str(s.music_dir / "journey-0000000a.mp3")], check=True)
    cat.save(s.music_dir, {"tracks": [{"id": "journey-0000000a", "style": "journey"}]})
    _request(conn, uid, "s1", 1)

    assert run_render(conn, s, "s1") == "done"  # no song asked for: the server picks the trip song
    row = conn.execute("SELECT path, music FROM story_renders").fetchone()
    assert row["music"] == "journey-0000000a"
    info = subprocess.run(["ffmpeg", "-nostdin", "-i", row["path"]], capture_output=True, text=True).stderr
    assert "Audio: aac" in info and "Video: h264" in info
    dur = info.split("Duration: ")[1].split(",")[0]
    assert abs(float(dur.split(":")[2]) - 3.0) < 0.2

    # An empty music folder: a silent video, recorded as "".
    (s.music_dir / "journey-0000000a.mp3").unlink()
    conn.execute("UPDATE story_renders SET music = NULL")
    assert run_render(conn, s, "s1") == "done"
    row = conn.execute("SELECT path, music FROM story_renders").fetchone()
    assert row["music"] == ""
    assert "Audio:" not in subprocess.run(["ffmpeg", "-nostdin", "-i", row["path"]], capture_output=True, text=True).stderr

