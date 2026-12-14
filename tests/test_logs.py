"""Readable logs: the API's line per app call, the worker's progress line, plain wording."""

import logging

from helpers import add_media, add_user

from memories import logs
from memories.api import requestlog


def _lines(caplog, name):
    return [r.getMessage() for r in caplog.records if r.name == name]


def test_one_line_per_app_call_without_query_or_token(client, seafile, caplog):
    token = seafile.add_user("lg", "pw", "lg@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    caplog.set_level(logging.INFO, logger="memories.api.requests")
    caplog.clear()

    client.get("/memories/v1/search", params={"q": "secret beach"}, headers=h)
    client.get("/memories/v1/stories", headers=h)
    client.get("/memories/v1/stories/story_nope", headers=h)     # 404: an ordinary answer
    client.get("/memories/v1/stories")                           # no token
    client.get("/memories/v1/health/live")                       # Docker's check: not logged
    lines = _lines(caplog, "memories.api.requests")

    assert any(x.startswith("GET /search -> 200 in ") and x.endswith(f"(user {uid})") for x in lines)
    assert any(x.startswith("GET /stories -> 200 in ") for x in lines)
    assert any(x.startswith("GET /stories/story_nope -> 404") for x in lines)
    assert any(x.startswith("GET /stories -> 401") and "user" not in x for x in lines)
    assert not any("health" in x for x in lines)
    text = "\n".join(lines)
    assert "secret" not in text and "q=" not in text and token not in text
    no_token = next(r for r in caplog.records if r.getMessage().startswith("GET /stories -> 401"))
    assert no_token.levelno == logging.WARNING


def test_thumbnails_are_summed_up(caplog):
    caplog.set_level(logging.INFO, logger="memories.api.requests")
    rl = requestlog.RequestLog()
    for i in range(230):
        rl.record("GET", f"/memories/v1/media/{i}/thumb", 200, 0.01, 3)
    rl.record("GET", "/memories/v1/music/jazzy-1a2b3c4d.mp3", 200, 0.01, 3)
    assert _lines(caplog, "memories.api.requests") == []  # not yet a minute
    rl.flush(force=True)
    assert _lines(caplog, "memories.api.requests") == [
        "app loaded 231 pictures (thumbnails, faces, videos, music) in the last minute (user 3)"]
    rl.record("GET", "/memories/v1/media/5/thumb", 404, 0.01, 3)  # a missing one is its own line
    assert _lines(caplog, "memories.api.requests")[-1].startswith("GET /media/5/thumb -> 404")


def test_worker_progress_line(conn, env, caplog):
    from memories import worker as worker_mod
    from memories.config import get_settings

    u = add_user(conn, "wk@x")
    for i in range(5):
        add_media(conn, u, f"2026-01-0{i + 1}T10:00:00", status="new")
    w = worker_mod.Worker.__new__(worker_mod.Worker)
    w.settings, w.conn = get_settings(), conn
    w.progress_last, w.progress_at, w.quiet_note_at, w.caught_up, w.seafile_down_until = None, 0.0, 0.0, False, 0.0
    caplog.set_level(logging.INFO, logger="memories.worker")

    assert w.log_progress(force=True) is None  # baseline
    ids = [r[0] for r in conn.execute("SELECT id FROM media WHERE user_id = ? LIMIT 3", (u,))]
    conn.execute(f"UPDATE media SET status = 'indexed' WHERE id IN ({','.join('?' * len(ids))})", ids)
    for mid in ids:
        conn.execute("INSERT INTO jobs (media_id, stage, model_version, status, attempts, created_at, updated_at) "
                     "VALUES (?, 'embed', 'v', 'done', 0, 0, 0)", (mid,))
        conn.execute("INSERT INTO jobs (media_id, stage, model_version, status, attempts, created_at, updated_at) "
                     "VALUES (?, 'faces', 'v', 'pending', 0, 0, 0)", (mid,))
    line = w.log_progress(force=True)
    assert line == "last minute: 3 photos and videos indexed, 3 tagged | waiting: 2 to index, 3 AI jobs"

    conn.execute("UPDATE media SET status = 'indexed' WHERE user_id = ?", (u,))
    conn.execute("UPDATE jobs SET status = 'done'")
    assert w.log_progress(force=True) == "last minute: 2 photos and videos indexed, 3 checked for faces | all caught up"
    assert w.log_progress(force=True) is None  # nothing new: no line


def test_crawl_line_and_wording():
    from memories.indexer.crawler import CrawlStats
    from memories.worker import describe_crawl

    s = CrawlStats(repos_seen=4, repos_walked=2, repos_skipped_encrypted=1, added=15, changed=1, missing=2)
    assert describe_crawl(s) == ("checked 2 libraries (1 unchanged): 15 new, 1 changed, 2 gone files; "
                                 "skipped 1 encrypted library")
    assert describe_crawl(CrawlStats(repos_seen=1, repos_walked=1)) == "checked 1 library: no changes"
    assert logs.duration(0.034) == "34 ms" and logs.duration(3.24) == "3.2 s"
    assert logs.duration(342) == "5 min 42 s" and logs.duration(7300) == "2 h 1 min"
    assert logs.n(1240) == "1,240" and logs.plural(1, "photo") == "1 photo"
