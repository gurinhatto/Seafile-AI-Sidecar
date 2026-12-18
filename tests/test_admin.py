"""The admin page: who may see it, what it shows, and that it keeps no names or ids."""

import json

import httpx
import pytest
from helpers import add_media

from memories.api import requestlog


@pytest.fixture
def admin_env(env, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "Ana@Example.com, boss@example.com")
    monkeypatch.setenv("LLM_URL", "")
    from memories import config

    config.reset_settings()
    monkeypatch.setattr(requestlog, "api_stats", requestlog.ApiStats())
    yield
    config.reset_settings()


def _login(client, seafile, name, email):
    token = seafile.add_user(name, "pw", email)
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    return h, uid


def test_only_admins_see_the_status(admin_env, client, seafile, monkeypatch):
    ana, _ = _login(client, seafile, "ana", "ana@example.com")  # case-insensitive match
    ben, _ = _login(client, seafile, "ben", "ben@example.com")
    assert client.get("/memories/v1/admin/status").status_code == 401
    assert client.get("/memories/v1/admin/status", headers=ben).status_code == 403
    r = client.get("/memories/v1/admin/status", headers=ana)
    assert r.status_code == 200
    d = r.json()
    assert set(d) >= {"system", "worker", "curator", "llm", "api", "users"}
    assert d["system"]["seafile_reachable"] is True
    assert d["llm"] == {"configured": False}
    assert [u["email"] for u in d["users"]] == ["ana@example.com", "ben@example.com"]

    # No ADMIN_EMAILS: the page is off for everyone.
    monkeypatch.setenv("ADMIN_EMAILS", "")
    from memories import config

    config.reset_settings()
    r = client.get("/memories/v1/admin/status", headers=ana)
    assert r.status_code == 404 and "ADMIN_EMAILS" in r.json()["detail"]


def test_page_is_served_with_strict_headers(admin_env, client):
    r = client.get("/memories/admin", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/memories/admin/"
    r = client.get("/memories/admin/")
    assert r.status_code == 200 and "OrangeDrive admin" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
    assert client.get("/memories/admin/admin.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/memories/admin/admin.css").status_code == 200
    assert client.get("/memories/admin/../app.py").status_code == 404
    assert client.get("/memories/admin/secrets.txt").status_code == 404


def test_page_is_an_installable_app(admin_env, client):
    import json as _json

    page = client.get("/memories/admin/").text
    assert 'rel="manifest" href="manifest.webmanifest"' in page and "data-install" in page
    r = client.get("/memories/admin/manifest.webmanifest")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/manifest+json")
    m = _json.loads(r.text)
    assert m["display"] == "standalone" and m["scope"] == m["start_url"] == "/memories/admin/"
    sizes = {(i["sizes"], i.get("purpose", "any")) for i in m["icons"]}
    assert ("192x192", "any") in sizes and ("512x512", "any") in sizes and ("512x512", "maskable") in sizes
    for i in m["icons"]:
        png = client.get(f"/memories/admin/{i['src']}")
        assert png.status_code == 200 and png.content[:8] == b"\x89PNG\r\n\x1a\n"
    sw = client.get("/memories/admin/sw.js")
    assert sw.status_code == 200 and sw.headers["content-type"].startswith("text/javascript")
    assert "/memories/v1" in sw.text            # the API is never cached
    csp = client.get("/memories/admin/").headers["content-security-policy"]
    assert "manifest-src 'self'" in csp and "worker-src 'self'" in csp


def test_api_stats_keep_route_templates_not_names(admin_env, client, seafile, conn):
    h, uid = _login(client, seafile, "ana", "ana@example.com")
    add_media(conn, uid, "2024-01-01T10:00:00")
    client.get("/memories/v1/albums/place:Secret Beach/items", headers=h)
    client.get("/memories/v1/people/4242", headers=h)       # 405 or 404: still a template
    client.get("/memories/v1/no-such-thing/Private-Name", headers=h)
    client.get("/memories/v1/stories", headers=h)
    client.get("/memories/v1/admin/status", headers=h)        # the page's own calls: not counted

    d = client.get("/memories/v1/admin/status", headers=h).json()["api"]
    text = json.dumps(d)
    assert "Secret Beach" not in text and "Private-Name" not in text and "4242" not in text
    routes = {r["route"] for r in d["routes"]}
    assert "GET /albums/{album_id}/items" in routes and "GET /stories" in routes
    assert "GET unknown route" in routes
    assert not any("admin" in r for r in routes)
    assert d["last_hour"]["calls"] >= 4 and d["in_flight"] == 0
    assert len(d["minutes"]) == 1


def test_api_stats_minutes_problems_and_pictures():
    t = [1_000_000.0]
    s = requestlog.ApiStats(clock=lambda: t[0])
    s.record("GET", "/stories", 200, 0.05, 1, bulk=False)
    s.record("GET", "/media/{media_id}/thumb", 200, 0.01, 1, bulk=True)
    s.record("GET", "/search", 200, 1.5, 1, bulk=False)          # slow
    s.record("GET", "/stories", 500, 0.2, 1, bulk=False)         # error
    s.record("GET", "/people", 401, 0.01, None, bulk=False)      # refused
    s.record("GET", "/media/{media_id}", 404, 0.01, 1, bulk=False)  # normal for the apps: not a problem
    t[0] += 120
    s.record("GET", "/stories", 200, 0.05, 1, bulk=False)
    snap = s.snapshot()
    assert snap["last_hour"] == {"calls": 6, "pictures": 1, "errors": 1, "rejected": 1, "slow": 1}
    assert [m["calls"] for m in snap["minutes"]] == [5, 1]
    assert [(p["route"], p["status"]) for p in snap["problems"]] == [("/people", 401), ("/stories", 500), ("/search", 200)]
    stories = next(r for r in snap["routes"] if r["route"] == "GET /stories")
    assert stories["calls"] == 3 and stories["errors"] == 1
    t[0] += 3700  # an hour later: the old minutes drop out, routes stay
    assert s.snapshot()["minutes"] == [] and s.snapshot()["routes"]


def test_worker_and_curator_history(admin_env, client, seafile, conn, monkeypatch):
    from memories import worker as worker_mod
    from memories.config import get_settings
    from memories.curator.service import Curator

    h, uid = _login(client, seafile, "ana", "ana@example.com")
    # The worker writes a minute; the admin status shows it.
    w = worker_mod.Worker.__new__(worker_mod.Worker)
    w.settings, w.conn, w.seafile_down_until = get_settings(), conn, 0.0
    monkeypatch.setattr(worker_mod, "is_idle", lambda *_: True)
    for _ in range(worker_mod.MINUTES_KEPT + 3):
        w.record_minute({"media_new": 4, "embed_pending": 7, "faces_error": 1},
                        lambda k: {"media_indexed": 2, "embed_done": 3, "faces_error": 1}.get(k, 0))
    conn.execute("INSERT INTO kv (key, value) VALUES ('worker_heartbeat', strftime('%s','now'))")

    # The curator remembers finished jobs; a running one shows how long it has run.
    cur = Curator.__new__(Curator)
    cur.conn, cur.mode = conn, None
    cur.remember({"kind": "caption", "target": "7"}, 330.0, None)
    cur.remember({"kind": "caption", "target": "8"}, 270.0, None)
    cur.remember({"kind": "story", "target": "s:1"}, 60.0, "ValueError: bad json")
    for i in range(3):
        conn.execute("INSERT INTO llm_jobs (user_id, kind, target, model_version, status, created_at, updated_at) "
                     "VALUES (?, 'caption', ?, 'v', 'pending', 0, 0)", (uid, str(100 + i)))
    conn.execute("INSERT INTO llm_jobs (user_id, kind, target, model_version, status, created_at, updated_at) "
                 "VALUES (?, 'caption', '99', 'v', 'running', 0, strftime('%s','now') - 90)", (uid,))

    d = client.get("/memories/v1/admin/status", headers=h).json()
    wk = d["worker"]
    assert len(wk["minutes"]) == worker_mod.MINUTES_KEPT
    assert wk["minutes"][-1] == {**wk["minutes"][-1], "indexed": 2, "ai": {"embed": 3}, "failed": 1,
                                 "waiting_index": 4, "waiting_ai": 7, "idle": True, "seafile_down": False}
    assert wk["last_seen_seconds"] is not None and wk["last_seen_seconds"] < 5
    c = d["curator"]
    assert [j["job"] for j in c["recent"]] == ["title for story s:1", "caption for photo 8", "caption for photo 7"]
    assert c["recent"][0]["ok"] is False and "bad json" in c["recent"][0]["error"]
    assert c["pace"]["caption"] == {"avg_seconds": 300.0, "jobs": 2, "pending": 3, "work_seconds_left": 900}
    assert c["running"][0]["job"] == "caption for photo 99" and 85 <= c["running"][0]["seconds"] <= 100


def test_model_server_status(admin_env):
    from memories import admin
    from memories.config import get_settings

    s = get_settings()
    import dataclasses

    s = dataclasses.replace(s, llm_url="http://llm.test:11434")

    def ollama(request: httpx.Request) -> httpx.Response:
        return {
            "/api/version": httpx.Response(200, json={"version": "0.13.1"}),
            "/api/ps": httpx.Response(200, json={"models": [{"name": "qwen3-vl:4b-instruct", "size": 6_000_000_000,
                                                             "size_vram": 0, "expires_at": "2026-12-16T10:00:00Z"}]}),
            "/api/tags": httpx.Response(200, json={"models": [{"name": "qwen3-vl:4b-instruct", "size": 3_300_000_000}]}),
        }[request.url.path]

    out = admin.llm(s, httpx.MockTransport(ollama))
    assert out["reachable"] and out["ollama"] and out["version"] == "0.13.1"
    assert out["loaded"][0]["name"] == "qwen3-vl:4b-instruct" and out["installed"][0]["size"] == 3_300_000_000

    def down(request):
        raise httpx.ConnectError("Name or service not known")

    out = admin.llm(s, httpx.MockTransport(down))
    assert out["reachable"] is False and "not known" in out["error"]

    def llama_server(request):
        return httpx.Response(404)

    out = admin.llm(s, httpx.MockTransport(llama_server))
    assert out["reachable"] and out["ollama"] is False


# -- management ----------------------------------------------------------------------------------


def _job(conn, media_id, stage, status="pending", priority=0):
    return conn.execute("INSERT INTO jobs (media_id, stage, model_version, priority, status, created_at, updated_at) "
                        "VALUES (?, ?, 'v', ?, ?, 0, 0)", (media_id, stage, priority, status)).lastrowid


def test_worker_queue_reorder_retry_skip(admin_env, client, seafile, conn):
    from memories.ai.jobs import pick_job

    h, uid = _login(client, seafile, "ana", "ana@example.com")
    m = [add_media(conn, uid, "2024-01-01T10:00:00") for _ in range(4)]
    new = _job(conn, m[0], "embed")
    old = _job(conn, m[1], "embed", priority=1)            # backfill: only when the Pi is idle
    failed = _job(conn, m[2], "faces", status="error")
    other = _job(conn, m[3], "embed")

    q = client.get("/memories/v1/admin/jobs/worker", headers=h).json()
    assert [j["id"] for j in q["items"]] == [new, other, old] and q["items"][0]["position"] == 1
    assert q["items"][0]["name"].startswith("m") and q["items"][0]["thumb"].endswith(f"/{m[0]}/thumb")

    # Move the backfill job to the top: it runs next, even while the Pi is busy.
    r = client.post("/memories/v1/admin/jobs/worker", json={"action": "top", "ids": [old]}, headers=h).json()
    assert r == {"changed": 1}
    assert pick_job(conn, ["embed"], allow_backfill=False)["id"] == old
    client.post("/memories/v1/admin/jobs/worker", json={"action": "skip", "ids": [other]}, headers=h)
    client.post("/memories/v1/admin/jobs/worker", json={"action": "retry", "ids": [failed]}, headers=h)
    st = dict(conn.execute(f"SELECT id, status FROM jobs WHERE id IN ({other}, {failed})").fetchall())
    assert st == {other: "skipped", failed: "pending"}
    assert client.get("/memories/v1/admin/jobs/worker?status=skipped", headers=h).json()["total"] == 1
    assert client.post("/memories/v1/admin/jobs/worker", json={"action": "explode", "ids": [new]}, headers=h).status_code == 400
    assert client.post("/memories/v1/admin/jobs/worker", json={"action": "top", "ids": []}, headers=h).status_code == 400


def test_curator_queue_priorities_and_batch(admin_env, client, seafile, conn):
    from memories.config import get_settings
    from memories.curator import queue
    from memories.db import kv_set

    h, uid = _login(client, seafile, "ana", "ana@example.com")
    v = get_settings().llm_version
    ids = [conn.execute("INSERT INTO llm_jobs (user_id, kind, target, model_version, priority, rank, created_at, updated_at) "
                        "VALUES (?, 'caption', ?, ?, 3, ?, 0, 0)", (uid, str(add_media(conn, uid, "2024-01-01T10:00:00")), v, -k)
                        ).lastrowid for k in range(4)]
    assert [j["id"] for j in queue.pick(conn, get_settings(), 4)] == ids[::-1]   # nicest (lowest rank) first

    client.post("/memories/v1/admin/jobs/curator", json={"action": "top", "ids": [ids[0]]}, headers=h)
    client.post("/memories/v1/admin/jobs/curator", json={"action": "bottom", "ids": [ids[3]]}, headers=h)
    client.post("/memories/v1/admin/jobs/curator", json={"action": "priority", "ids": [ids[1]], "priority": 1}, headers=h)
    assert [j["id"] for j in queue.pick(conn, get_settings(), 4)] == [ids[0], ids[1], ids[2], ids[3]]
    assert client.post("/memories/v1/admin/jobs/curator", json={"action": "priority", "ids": [ids[1]], "priority": 9},
                       headers=h).status_code == 400

    kv_set(conn, "curator_batch", json.dumps({"at": 1, "mode": "night", "ids": ids[:2]}))
    conn.execute("UPDATE llm_jobs SET status = 'running', updated_at = strftime('%s','now') WHERE id = ?", (ids[0],))
    d = client.get("/memories/v1/admin/jobs/curator", headers=h).json()
    assert [j["in_batch"] for j in d["items"]] == [True, False, False]   # the running one is not pending
    assert [j["status"] for j in d["batch_detail"]["jobs"]] == ["running", "pending"]
    assert d["items"][0]["priority_name"] == "story titles" and d["items"][0]["thumb"]

    assert client.post("/memories/v1/admin/curator/plan", headers=h).json() == {"ok": True}
    assert conn.execute("SELECT 1 FROM kv WHERE key = 'curator_plan_now'").fetchone()


def test_photos_show_what_each_model_found_for_own_content_only(admin_env, client, seafile, conn, monkeypatch, tmp_path):
    h, uid = _login(client, seafile, "ana", "ana@example.com")
    _, bid = _login(client, seafile, "ben", "ben@example.com")
    mine = add_media(conn, uid, "2024-01-01T10:00:00", place="Tofo")
    his = add_media(conn, bid, "2024-01-01T10:00:00")
    conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, 'beach', 0.9)", (mine,))
    conn.execute("INSERT INTO media_caption (media_id, model_version, caption, tags, rejected, updated_at) "
                 "VALUES (?, 'v', 'Two people on a beach', '[\"sea\"]', '[\"document\"]', 1)", (mine,))
    conn.execute("INSERT INTO media_text (media_id, model_version, text) VALUES (?, 'ocr', 'HOTEL')", (mine,))
    _job(conn, mine, "embed", status="done")

    lst = client.get("/memories/v1/admin/media?has=caption", headers=h).json()
    assert [i["id"] for i in lst["items"]] == [mine] and lst["items"][0]["tags"] == ["beach"]
    assert client.get("/memories/v1/admin/media", headers=h).json()["total"] == 1  # not ben's
    d = client.get(f"/memories/v1/admin/media/{mine}", headers=h).json()
    assert d["caption"]["rejected"] == ["document"] and d["text"]["text"] == "HOTEL" and d["place"] == "Tofo"
    assert d["tags"] == [{"label": "beach", "score": 0.9}] and d["jobs"][0]["stage"] == "embed"
    assert client.get(f"/memories/v1/admin/media/{his}", headers=h).status_code == 403
    assert client.get(f"/memories/v1/admin/media/{his}/thumb", headers=h).status_code == 403
    assert client.get(f"/memories/v1/admin/media/{mine}/thumb", headers=h).status_code == 404  # no file in tests
    # Ben's jobs are listed (ids, state), but without a name or thumbnail.
    _job(conn, his, "embed")
    items = client.get("/memories/v1/admin/jobs/worker", headers=h).json()["items"]
    his_job = next(j for j in items if j["media_id"] == his)
    assert his_job["name"] is None and his_job["thumb"] is None

    # Run again: the steps go first in line, and a new caption is asked for.
    r = client.post(f"/memories/v1/admin/media/{mine}/redo", json={"stages": ["embed"], "caption": True}, headers=h).json()
    assert r == {"jobs": 1, "caption": 1}
    assert conn.execute("SELECT status, priority FROM jobs WHERE media_id = ?", (mine,)).fetchone()[:] == ("pending", -1)
    assert conn.execute("SELECT priority FROM llm_jobs WHERE target = ?", (str(mine),)).fetchone()[0] == -1

    monkeypatch.setenv("ADMIN_CONTENT_ALL", "1")
    from memories import config

    config.reset_settings()
    assert client.get(f"/memories/v1/admin/media/{his}", headers=h).status_code == 200


def test_upcoming_stories_and_their_actions(admin_env, client, seafile, conn):
    from datetime import date

    h, uid = _login(client, seafile, "ana", "ana@example.com")
    mid = add_media(conn, uid, "2024-01-01T10:00:00")
    today = date.today().isoformat()
    conn.execute("INSERT INTO stories (id, user_id, for_date, type, title, items, created_at) VALUES "
                 "('story_a', ?, ?, 'trip', 'Lisbon', ?, 0)", (uid, today, json.dumps([{"media_id": mid, "duration": 3}])))
    d = client.get("/memories/v1/admin/stories?days=2", headers=h).json()
    s = d["stories"][0]
    assert s["title"] == "Lisbon" and s["ai_title"] is False and s["items"][0]["media_id"] == mid and len(d["dates"]) == 2

    assert client.post("/memories/v1/admin/stories/story_a", json={"action": "title"}, headers=h).json() == {"ok": True}
    assert conn.execute("SELECT status, priority FROM llm_jobs WHERE kind = 'story'").fetchone()[:] == ("pending", -1)
    client.post("/memories/v1/admin/stories/story_a", json={"action": "hide"}, headers=h)
    s = client.get("/memories/v1/admin/stories", headers=h).json()["stories"][0]
    assert s["hidden"] is True and s["title_job"]["status"] == "pending"
    assert client.post("/memories/v1/admin/stories/nope", json={"action": "hide"}, headers=h).status_code == 404


def test_tasks_are_carried_out_by_the_worker(admin_env, client, seafile, conn, monkeypatch):
    from memories import worker as worker_mod
    from memories.config import get_settings

    h, uid = _login(client, seafile, "ana", "ana@example.com")
    for kind in ("crawl", "stories", "backup", "crawl"):
        assert client.post("/memories/v1/admin/tasks", json={"kind": kind, "user_id": uid, "days": 1}, headers=h).status_code == 200
    assert client.post("/memories/v1/admin/tasks", json={"kind": "format-disk"}, headers=h).status_code == 400
    assert len(client.get("/memories/v1/admin/tasks", headers=h).json()["tasks"]) == 3  # the second crawl was the same ask

    w = worker_mod.Worker.__new__(worker_mod.Worker)
    w.settings, w.conn, w.music_proc = get_settings(), conn, None
    while w.admin_task_step():
        pass
    done = {t["kind"]: t for t in client.get("/memories/v1/admin/tasks", headers=h).json()["tasks"]}
    assert all(t["status"] == "done" for t in done.values()), done
    assert conn.execute("SELECT 1 FROM crawl_requests WHERE user_id = ?", (uid,)).fetchone()
    assert done["backup"]["result"].startswith("written to memories-")


def test_settings_hide_secrets(admin_env, client, seafile):
    h, _ = _login(client, seafile, "ana", "ana@example.com")
    s = {x["name"]: x["value"] for x in client.get("/memories/v1/admin/settings", headers=h).json()["settings"]}
    assert s["secret_key"] == "(set)" and s["admin_emails"] == ["ana@example.com", "boss@example.com"]
    assert "Fernet" not in json.dumps(s)


def test_curator_can_be_paused_and_resumed_from_the_page(admin_env, client, seafile, conn):
    h, _ = _login(client, seafile, "ana", "ana@example.com")
    r = client.post("/memories/v1/admin/curator/pause", headers=h, json={"hours": 3})
    assert r.status_code == 200 and r.json()["paused"]["until"] > r.json()["paused"]["at"]
    assert client.get("/memories/v1/admin/status", headers=h).json()["curator"]["paused"]["until"]
    assert client.get("/memories/v1/admin/jobs/curator", headers=h).json()["paused"]
    assert client.post("/memories/v1/admin/curator/pause", headers=h, json={"hours": -1}).status_code == 400
    assert client.post("/memories/v1/admin/curator/pause", headers=h, json={}).json()["paused"]["until"] is None
    assert client.post("/memories/v1/admin/curator/resume", headers=h, json={}).json() == {"paused": None}
    assert client.get("/memories/v1/admin/status", headers=h).json()["curator"]["paused"] is None
