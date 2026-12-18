"""The curator: guard, queue order, the three tasks with a fake model, the API around them."""

import dataclasses
import hashlib
import json
from datetime import date, datetime

import httpx
import numpy as np
import pytest
from helpers import add_media

from memories.curator import guard, llm as llm_mod, queue
from memories.curator.service import Curator


# -- guard ------------------------------------------------------------------------------


def test_window_parsing_and_wrapping():
    w = guard.parse_window("22:00-06:00")
    assert guard.in_window(w, datetime(2026, 12, 12, 23, 30))
    assert guard.in_window(w, datetime(2026, 12, 12, 5, 59))
    assert not guard.in_window(w, datetime(2026, 12, 12, 12, 0))
    assert guard.seconds_until_window(w, datetime(2026, 12, 12, 21, 0)) == 3600
    night = guard.parse_window("01:00-06:30")
    assert guard.seconds_until_window(night, datetime(2026, 12, 12, 7, 0)) == 18 * 3600
    assert guard.parse_window("always") is None and guard.in_window(None, datetime.now())


def test_cpu_percent_from_proc_stat(monkeypatch):
    seq = iter([(1000, 800), (2000, 1000)])  # 1000 ticks, 200 idle -> 80% busy
    monkeypatch.setattr(guard, "_cpu_times", lambda path="": next(seq))
    assert guard.cpu_percent(sample=0) == pytest.approx(80.0)


def test_busy_reasons(monkeypatch, env):
    from memories.config import get_settings

    s = get_settings()
    monkeypatch.setattr(guard, "mem_available_mb", lambda: 4000)
    monkeypatch.setattr(guard, "max_temp_c", lambda: 55.0)
    assert guard.busy_reason(s, cpu=79.0) is None
    assert guard.busy_reason(s, cpu=80.0).startswith("cpu 80%")
    monkeypatch.setattr(guard, "mem_available_mb", lambda: 500)
    assert guard.busy_reason(s, cpu=10.0).startswith("memory")
    monkeypatch.setattr(guard, "mem_available_mb", lambda: 4000)
    monkeypatch.setattr(guard, "max_temp_c", lambda: 85.0)
    assert guard.busy_reason(s, cpu=10.0).startswith("temperature")


def test_parse_json_tolerates_thinking_and_fences():
    assert llm_mod.parse_json('<think>hmm {"x": 0}</think>```json\n{"title": "A"}\n```') == {"title": "A"}
    with pytest.raises(llm_mod.LlmBadAnswer):
        llm_mod.parse_json("no json here")


# -- a fake model server ------------------------------------------------------------------


class FakeQwen:
    def __init__(self):
        self.calls: list[dict] = []
        self.down = False
        self.installed = ["qwen3-vl:4b"]
        self.pulls: list[str] = []
        self.pull_ok = True
        self.unloads: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": n} for n in self.installed]})
        if request.url.path == "/api/pull":
            self.pulls.append(json.loads(request.content)["model"])
            lines = [{"status": "pulling manifest"},
                     {"status": "pulling abc", "total": 1000, "completed": 0},
                     {"status": "pulling abc", "total": 1000, "completed": 500},
                     {"status": "pulling abc", "total": 1000, "completed": 1000},
                     {"status": "success"}] if self.pull_ok else [{"error": "no space left on device"}]
            self.installed += [self.pulls[-1]] if self.pull_ok else []
            return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())
        if request.url.path == "/api/generate":
            body = json.loads(request.content)
            assert body.get("keep_alive") == 0
            self.unloads.append(body["model"])
            return httpx.Response(200, json={"done": True, "done_reason": "unload"})
        assert request.url.path in ("/v1/chat/completions", "/api/chat")
        native = request.url.path == "/api/chat"
        body = json.loads(request.content)
        self.calls.append(body)
        msg = body["messages"][1]
        user = msg["content"]
        if isinstance(user, list) or msg.get("images"):  # a photo: caption
            answer = {"caption": "A red lighthouse at sunset by the sea",
                      "tags": ["sunset", "Sea", "lighthouse", "beach"], "wrong": ["document", "sunset"]}
        elif "album holds" in user:
            answer = {"title": "Beach days and birthdays"}
        else:
            ids = [int(x.split("]")[0]) for x in user.split("[")[1:] if x.split("]")[0].isdigit()]
            answer = {"title": "Golden evenings by the lighthouse", "subtitle": "Inhambane, July 2024",
                      "captions": {f"[{i}]": f"Moment {i}" for i in ids} | {"999999": "not in the story"}}
        text = "<think>ok</think>" + json.dumps(answer)
        if native:
            return httpx.Response(200, json={"message": {"role": "assistant", "content": text}, "done": True})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}]})


@pytest.fixture
def qwen(env, monkeypatch):
    monkeypatch.setenv("LLM_URL", "http://llm.test:11434")
    monkeypatch.setenv("LLM_MODEL", "qwen3-vl:4b")
    monkeypatch.setenv("LLM_WINDOW", "always")
    monkeypatch.setenv("LLM_BATCH_SIZE", "50")
    monkeypatch.setenv("LLM_THREADS", "6")
    from memories import config

    config.reset_settings()
    fake = FakeQwen()
    llm_mod.set_transport(httpx.MockTransport(fake.handler))
    monkeypatch.setattr(guard, "busy_reason", lambda settings, cpu=None: None)
    yield fake
    llm_mod.set_transport(None)


def _thumb(env, key):
    from PIL import Image

    from memories.config import get_settings
    from memories.indexer.thumbs import thumb_path

    p = thumb_path(get_settings().thumbs_dir, key, 1024)
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (300, 200), (200, 120, 40)).save(p)


def _face(conn, uid, mid, pid):
    emb = np.ones(512, np.float32).tobytes()
    conn.execute(
        """INSERT INTO faces (media_id, user_id, x, y, w, h, det_score, embedding, model_version, person_id)
           VALUES (?, ?, 0.3, 0.3, 0.2, 0.2, 0.9, ?, 'v', ?)""", (mid, uid, emb, pid))


def _library(client, seafile, conn, env):
    token = seafile.add_user("ana", "pw", "ana@example.com")
    h = {"Authorization": f"Token {token}"}
    uid = client.get("/memories/v1/auth/me", headers=h).json()["id"]
    ids = []
    for i in range(8):
        mid = add_media(conn, uid, f"2024-07-0{i + 1}T18:00:00", thumb_key=f"cc/{i}", place="Inhambane, Mozambique",
                        aesthetic=float(i))
        _thumb(env, f"cc/{i}")
        conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, 'document', 0.5), (?, 'sunset', 0.3)",
                     (mid, mid))
        ids.append(mid)
    pid = conn.execute("INSERT INTO people (user_id, created_at) VALUES (?, 0)", (uid,)).lastrowid
    for mid in ids[:6]:
        _face(conn, uid, mid, pid)
    conn.execute("UPDATE people SET cover_face_id = (SELECT MIN(id) FROM faces) WHERE id = ?", (pid,))
    items = json.dumps([{"media_id": m, "duration": 3.0, "caption": ""} for m in ids[:4]])
    conn.execute(
        """INSERT INTO stories (id, user_id, for_date, type, title, subtitle, items, cover, score, created_at)
           VALUES ('story_abc', ?, ?, 'trip', 'Inhambane, July 2024', '3 days', ?, ?, 1, 0)""",
        (uid, date.today().isoformat(), items, ids[0]),
    )
    return h, uid, ids, pid


def test_queue_order_puts_story_photos_and_people_first(client, seafile, conn, env, qwen):
    from memories.config import get_settings

    _, uid, ids, pid = _library(client, seafile, conn, env)
    stats = queue.plan(conn, get_settings())
    assert stats == {"caption": 8, "story": 1, "person": 1}
    order = [(j["kind"], j["target"]) for j in queue.pick(conn, get_settings(), 50)]
    # Story photos and the person's photos (all but 7 and 8) first, then the story, the person,
    # then the other photos, nicest first.
    assert {t for k, t in order[:6]} == {str(m) for m in ids[:6]}
    assert order[6][0] == "story" and order[7] == ("person", f"{pid}:3")
    assert order[8:] == [("caption", str(ids[7])), ("caption", str(ids[6]))]
    assert queue.plan(conn, get_settings()) == {"caption": 0, "story": 0, "person": 0}  # idempotent


def test_curator_end_to_end(client, seafile, conn, env, qwen):
    h, uid, ids, pid = _library(client, seafile, conn, env)
    cur = Curator()
    cur.conn = conn
    cl = llm_mod.LlmClient(cur.settings)
    assert cur.step(cl) == cur.settings.llm_batch_pause
    assert cur.step(cl) == 300  # idle: nothing left
    assert queue.stats(conn, uid) == {"caption_done": 8, "story_done": 1, "person_done": 1}
    photos = [c for c in qwen.calls if c["messages"][1].get("images")]
    assert len(photos) == 8 and all(c["options"]["num_thread"] == 6 for c in qwen.calls)
    assert all(c["think"] is False for c in qwen.calls)

    # Tags: sunset confirmed (the model's "wrong" does not undo its own tag), beach added,
    # document rejected, unknown words ("lighthouse") left to the caption; "Sea" maps to beach.
    tags = {r["label"]: r["score"] for r in conn.execute("SELECT label, score FROM tags WHERE media_id = ?", (ids[0],))}
    assert tags == {"sunset": 0.9, "beach": 0.9, "document": 0.05}
    detail = client.get(f"/memories/v1/media/{ids[0]}", headers=h).json()
    assert detail["caption"] == "A red lighthouse at sunset by the sea" and "sunset" in detail["tags"]

    # The caption is searchable.
    res = client.get("/memories/v1/search", params={"q": "lighthouse"}, headers=h).json()
    assert {m["id"] for m in res["items"]} == set(ids)

    # A new CLIP run rewrites the tags table; the model's checks stay on top.
    from memories.ai import captions

    conn.execute("DELETE FROM tags WHERE media_id = ?", (ids[0],))
    conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, 'document', 0.6)", (ids[0],))
    captions.apply_tags(conn, ids[0])
    tags = {r["label"]: r["score"] for r in conn.execute("SELECT label, score FROM tags WHERE media_id = ?", (ids[0],))}
    assert tags == {"sunset": 0.9, "beach": 0.9, "document": 0.05}

    # The story gets the new title and slide captions, only for its own photos.
    st = client.get("/memories/v1/stories/story_abc", headers=h).json()
    assert st["title"] == "Golden evenings by the lighthouse" and st["subtitle"] == "Inhambane, July 2024"
    assert [i["caption"] for i in st["items"]] == [f"Moment {m}" for m in ids[:4]]
    # Rebuilt with other photos: the old title no longer applies.
    conn.execute("UPDATE stories SET items = ? WHERE id = 'story_abc'",
                 (json.dumps([{"media_id": m, "duration": 3.0, "caption": ""} for m in ids[:3]]),))
    assert client.get("/memories/v1/stories/story_abc", headers=h).json()["title"] == "Inhambane, July 2024"

    # The person: a suggested album title, and the app is asked to get a name.
    ppl = client.get("/memories/v1/people", headers=h).json()["people"]
    assert ppl[0]["album_title"] == "Beach days and birthdays" and ppl[0]["ask_name"] is True
    assert [p["id"] for p in client.get("/memories/v1/people/naming", headers=h).json()["people"]] == [pid]
    albums = client.get("/memories/v1/albums", headers=h).json()["albums"]
    person_album = next(a for a in albums if a["group"] == "People")
    assert person_album["id"] == f"person:{pid}" and person_album["title"] == "Beach days and birthdays"
    assert person_album["ask_name"] is True and person_album["count"] == 6
    items = client.get(f"/memories/v1/albums/person:{pid}/items", headers=h).json()["items"]
    assert len(items) == 6

    # "Not now", then a name: the name is the album's title.
    client.patch(f"/memories/v1/people/{pid}", json={"skip_naming": True}, headers=h)
    assert client.get("/memories/v1/people/naming", headers=h).json()["people"] == []
    p = client.patch(f"/memories/v1/people/{pid}", json={"name": "Avó Rosa"}, headers=h).json()
    assert p["album_title"] == "Avó Rosa" and p["ask_name"] is False

    # Another user sees none of it.
    other = seafile.add_user("ben", "pw", "ben@example.com")
    oh = {"Authorization": f"Token {other}"}
    assert client.get(f"/memories/v1/albums/person:{pid}/items", headers=oh).json()["items"] == []
    assert client.get("/memories/v1/search", params={"q": "lighthouse"}, headers=oh).json()["items"] == []

    status = client.get("/memories/v1/status", headers=h).json()["curator"]
    assert status["state"] == "idle" and status["queue"]["caption_done"] == 8


def test_hibernates_when_busy_and_sleeps_outside_the_window(client, seafile, conn, env, qwen, monkeypatch):
    _library(client, seafile, conn, env)
    cur = Curator()
    cur.conn = conn
    cl = llm_mod.LlmClient(cur.settings)
    monkeypatch.setattr(guard, "busy_reason", lambda settings, cpu=None: "cpu 93% >= 80%")
    assert cur.step(cl) == cur.settings.llm_hibernate_seconds
    assert qwen.calls == [] and json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])["state"] == "hibernating"

    # Busy in the middle of a batch: stops after the current job.
    answers = iter([None, "cpu 85% >= 80%"])
    monkeypatch.setattr(guard, "busy_reason", lambda settings, cpu=None: next(answers))
    assert cur.step(cl) == cur.settings.llm_hibernate_seconds
    assert len(qwen.calls) == 1

    cur.window = guard.parse_window("01:00-06:00")
    cur.settings = dataclasses.replace(cur.settings, llm_idle=False)
    assert cur.step(cl, at=datetime(2026, 12, 12, 23, 0)) == 600  # sleeps (in steps of at most 10 minutes)
    assert len(qwen.calls) == 1


def test_works_by_day_only_while_the_pi_is_idle_and_more_gently(client, seafile, conn, env, qwen, monkeypatch):
    _library(client, seafile, conn, env)
    cur = Curator()
    cur.conn = conn
    cur.window = guard.parse_window("01:00-06:00")
    cur.settings = dataclasses.replace(cur.settings, llm_idle_after=600, llm_idle_threads=3)
    cl = llm_mod.LlmClient(cur.settings)
    noon = datetime(2026, 12, 12, 12, 0)
    cur.now = lambda: noon
    limits = []

    def busy(settings, cpu=None, max_cpu=None):
        limits.append(max_cpu)
        return answer

    monkeypatch.setattr(guard, "busy_reason", busy)
    clock = [1000.0]
    cur.clock = lambda: clock[0]

    # Someone is using the Pi: nothing runs, it looks again in a minute.
    answer = "cpu 40% >= 25%"
    assert cur.step(cl, at=noon) == 60 and qwen.calls == []
    assert limits == [25.0]  # the stricter idle limit, not the night's 80%
    state = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])
    assert state["state"] == "sleeping" and state["mode"] == "idle" and "waiting for an idle Pi" in state["reason"]

    # Quiet, but not for long enough yet.
    answer = None
    assert cur.step(cl, at=noon) == 60 and qwen.calls == []
    clock[0] += 300
    assert cur.step(cl, at=noon) == 60 and qwen.calls == []

    # Ten quiet minutes: one photo, fewer threads, then a long rest.
    clock[0] += 300
    assert cur.step(cl, at=noon) == cur.settings.llm_idle_batch_pause == 180
    assert len(qwen.calls) == 1 and qwen.calls[0]["options"]["num_thread"] == 3
    state = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])
    assert state["state"] == "resting" and state["mode"] == "idle"

    # Activity again: it stops and the ten minutes start over.
    answer = "cpu 30% >= 25%"
    assert cur.step(cl, at=noon) == 60
    answer = None
    assert cur.step(cl, at=noon) == 60 and len(qwen.calls) == 1

    # At night: the night's limits, batch and threads, no waiting for idle.
    limits.clear()
    cur.now = lambda: datetime(2026, 12, 13, 2, 0)
    assert cur.step(cl) == cur.settings.llm_batch_pause
    assert limits[0] is None and all(x is None for x in limits) and len(qwen.calls) > 2  # a whole batch
    assert qwen.calls[-1]["options"]["num_thread"] == 6


def test_model_server_down_leaves_jobs_pending(client, seafile, conn, env, qwen):
    _library(client, seafile, conn, env)
    qwen.down = True
    cur = Curator()
    cur.conn = conn
    assert cur.step(llm_mod.LlmClient(cur.settings)) == 60  # cannot even check the model: look again soon
    cur.model_ready = True  # went down after the check: the job goes back untouched
    assert cur.step(llm_mod.LlmClient(cur.settings)) == 300
    rows = conn.execute("SELECT status, attempts FROM llm_jobs WHERE kind = 'caption'").fetchall()
    assert {(r["status"], r["attempts"]) for r in rows} == {("pending", 0)}


def test_new_model_version_requeues(client, seafile, conn, env, qwen, monkeypatch):
    from memories import config

    _library(client, seafile, conn, env)
    queue.plan(conn, config.get_settings())
    monkeypatch.setenv("LLM_MODEL_VERSION", "qwen3-vl-8b")
    config.reset_settings()
    assert queue.plan(conn, config.get_settings())["caption"] == 8
    assert {r[0] for r in conn.execute("SELECT DISTINCT model_version FROM llm_jobs")} == {"qwen3-vl-8b"}


def test_theme_story_across_years(conn):
    from helpers import add_user

    from memories.stories import builder

    u = add_user(conn, "t@x")
    for y in (2021, 2022, 2023, 2024):
        for i in range(4):
            mid = add_media(conn, u, f"{y}-0{i + 1}-10T19:00:00", phash=(y * 10 + i) * 1_000_003, sharpness=200 + i)
            conn.execute("INSERT INTO tags (media_id, label, score) VALUES (?, 'sunset', 0.9)", (mid,))
    d = next(date(2026, 12, k) for k in range(1, 31)
             if int(hashlib.sha1(f"{date(2026, 12, k)}:theme".encode()).hexdigest(), 16) % 3 == 1)
    s = builder.stories_theme(conn, u, d)
    assert len(s) == 1 and s[0].title == "Sunset through the years" and s[0].subtitle == "2021–2024"
    assert len({c.taken.year for c in s[0].items}) == 4


def test_a_job_that_times_out_counts_as_a_failed_attempt(client, seafile, conn, env, qwen):
    _library(client, seafile, conn, env)

    def slow(request):
        raise httpx.ReadTimeout("slow")

    def crash(request):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    llm_mod.set_transport(httpx.MockTransport(crash))
    with pytest.raises(llm_mod.LlmBadAnswer):
        llm_mod.LlmClient(Curator().settings).ask_json("s", "p")

    llm_mod.set_transport(httpx.MockTransport(slow))
    cur = Curator()
    cur.conn = conn
    cur.model_ready = True
    cl = llm_mod.LlmClient(cur.settings)
    for _ in range(3):
        cur.step(cl)
    first = conn.execute("SELECT status, attempts, error FROM llm_jobs ORDER BY priority, rank, id LIMIT 1").fetchone()
    assert first["status"] == "error" and first["attempts"] == 3 and "LLM_TIMEOUT" in first["error"]


def test_downloads_a_missing_model_first(client, seafile, conn, env, qwen):
    _library(client, seafile, conn, env)
    qwen.installed = ["llava:latest"]
    qwen.pull_ok = False
    cur = Curator()
    cur.conn = conn
    cl = llm_mod.LlmClient(cur.settings)
    assert cur.step(cl) == 300 and qwen.calls == []
    state = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])
    assert state["state"] == "model download failed" and "no space left" in state["reason"]

    qwen.pull_ok = True
    assert cur.step(cl) == cur.settings.llm_batch_pause  # downloads, then works in the same step
    assert qwen.pulls == ["qwen3-vl:4b", "qwen3-vl:4b"] and len(qwen.calls) > 0
    cur.step(cl)
    assert len(qwen.pulls) == 2  # checked once, not before every batch


def test_no_download_without_ollama_or_when_turned_off(client, seafile, conn, env, qwen, monkeypatch):
    from memories import config

    _library(client, seafile, conn, env)
    cur = Curator()
    cur.conn = conn
    qwen.installed = []
    monkeypatch.setenv("LLM_AUTO_PULL", "0")
    config.reset_settings()
    cur.settings = config.get_settings()
    assert cur.step(llm_mod.LlmClient(cur.settings)) == 300 and qwen.pulls == []
    assert "ollama pull qwen3-vl:4b" in json.loads(
        conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])["reason"]

    # A server without Ollama's API (llama-server): no check, straight to work.
    real = qwen.handler
    llm_mod.set_transport(httpx.MockTransport(
        lambda r: httpx.Response(404) if r.url.path.startswith("/api/") else real(r)))
    assert cur.step(llm_mod.LlmClient(cur.settings)) == cur.settings.llm_batch_pause
    assert qwen.calls and all("choices" not in c and "response_format" in c for c in qwen.calls)  # OpenAI style
    assert llm_mod._full_name("qwen3-vl") == "qwen3-vl:latest" and llm_mod._full_name("a/b:2b") == "a/b:2b"


def test_think_flag_is_dropped_when_the_server_rejects_it(env, qwen):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append("think" in body)
        if "think" in body:
            return httpx.Response(400, json={"error": '"qwen" does not support thinking'})
        return httpx.Response(200, json={"message": {"content": '{"title": "Ok"}'}})

    llm_mod.set_transport(httpx.MockTransport(handler))
    from memories.config import get_settings

    cl = llm_mod.LlmClient(get_settings())
    cl.ollama = True
    assert cl.ask_json("s", "p") == {"title": "Ok"} and seen == [True, False]


def test_a_cut_off_answer_keeps_its_complete_parts():
    # The real answer from the Pi, cut off at the token limit.
    text = ('{\n  "caption": "Dois indivíduos sentados na areia, olhando para o mar.",\n  "tags": [\n    "beach",\n'
            '    "nature",\n    "family"\n  ],\n  "wrong": [\n    "screenshot",\n    "document",\n    "receipt",\n    "whi')
    out = llm_mod.parse_json(text)
    assert out == {"caption": "Dois indivíduos sentados na areia, olhando para o mar.",
                   "tags": ["beach", "nature", "family"], "_partial": True}
    with pytest.raises(llm_mod.LlmBadAnswer):
        llm_mod.parse_json('{"capt')


def test_caption_request_constrains_the_answer(client, seafile, conn, env, qwen):
    _library(client, seafile, conn, env)
    cur = Curator()
    cur.conn = conn
    cur.step(llm_mod.LlmClient(cur.settings))
    photo = next(c for c in qwen.calls if c["messages"][1].get("images"))
    fmt = photo["format"]
    assert fmt["properties"]["wrong"]["items"]["enum"] == ["document", "sunset"]  # only the classifier's guesses
    assert fmt["properties"]["tags"]["maxItems"] == 6 and "wedding" in fmt["properties"]["tags"]["items"]["enum"]
    assert photo["options"]["num_predict"] == 400
    # Text-only tasks keep plain JSON mode.
    assert all(c["format"] == "json" for c in qwen.calls if not c["messages"][1].get("images"))


def test_rests_while_a_onedrive_import_runs(client, seafile, conn, env, qwen, monkeypatch):
    _library(client, seafile, conn, env)
    cur = Curator()
    cur.conn = conn
    cl = llm_mod.LlmClient(cur.settings)
    monkeypatch.setattr(guard, "busy_reason", lambda settings, cpu=None, max_cpu=None: None)
    conn.execute("INSERT INTO import_runs (user_id, source, repo_id, repo_name, target, batch_bytes, status, created_at, updated_at) "
                 "VALUES (1, '', 'lib1', 'Photos', '/', 1, 'running', 0, 0)")
    assert cur.step(cl) == cur.settings.llm_hibernate_seconds and qwen.calls == []
    state = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])
    assert state["state"] == "hibernating" and "OneDrive import" in state["reason"]
    conn.execute("UPDATE import_runs SET status = 'paused'")       # paused: the curator may work
    cur.step(cl)
    assert len(qwen.calls) >= 1
    conn.execute("UPDATE import_runs SET status = 'running'")
    cur.settings = dataclasses.replace(cur.settings, llm_wait_for_import=False)
    cur.step(cl)                                                       # LLM_WAIT_FOR_IMPORT=0: it does not rest
    state = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])
    assert state["state"] != "hibernating"


def test_prompts_use_mozambican_seasons(client, seafile, conn, env, qwen, monkeypatch):
    from memories.curator import region

    s = Curator().settings
    assert s.llm_home == "Mozambique"
    assert "hot rainy season" in region.season(s, "2024-12-25T10:00:00", ["Maputo, Mozambique"])
    assert "Christmas" in region.season(s, "2024-12-25T10:00:00", [None])
    assert "cool dry season" in region.season(s, "2024-07-02T10:00:00", ["Inhambane, Mozambique"])
    abroad = region.season(s, "2024-12-25T10:00:00", ["Lisbon, Portugal", "Maputo, Mozambique"])
    assert "abroad (Portugal)" in abroad and "hot rainy" not in abroad
    assert "no winter in December" in region.context(s)
    other = dataclasses.replace(s, llm_home="Kenya")
    assert "Kenya" in region.context(other) and region.season(other, "2024-12-25T10:00:00", [None]) == ""
    none = dataclasses.replace(s, llm_home="")
    assert region.context(none) == "" and region.season(none, "2024-12-25T10:00:00", [None]) == ""

    # The fixture's photos are from Inhambane in July: every prompt says so.
    _library(client, seafile, conn, env)
    monkeypatch.setattr(guard, "busy_reason", lambda settings, cpu=None, max_cpu=None: None)
    cur = Curator()
    cur.conn = conn
    cur.window = guard.parse_window("always")
    cl = llm_mod.LlmClient(cur.settings)
    for _ in range(5):
        cur.step(cl)

    def text(call):
        c = call["messages"][1]["content"]
        return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if isinstance(p, dict))

    prompts = [text(c) for c in qwen.calls]
    assert prompts and all("The family lives in Mozambique" in p for p in prompts)
    assert all("July is the cool dry season" in p for p in prompts if "slideshow" in p or "This photo" in p)
    assert any("slideshow" in p for p in prompts) and any("This photo" in p for p in prompts)


def test_paused_from_the_admin_page_it_unloads_the_model_and_waits(client, seafile, conn, env, qwen, monkeypatch):
    from memories import admin_actions as acts
    from memories.curator import service

    _library(client, seafile, conn, env)
    monkeypatch.setattr(guard, "busy_reason", lambda settings, cpu=None, max_cpu=None: None)
    cur = Curator()
    cur.conn = conn
    cl = llm_mod.LlmClient(cur.settings)

    acts.pause_curator(conn, 1)
    assert cur.step(cl) == service.PAUSE_CHECK and qwen.calls == []
    assert qwen.unloads == [cur.settings.llm_model]
    state = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'curator_state'").fetchone()[0])
    assert state["state"] == "paused" and "admin page" in state["reason"]
    cur.step(cl)
    assert len(qwen.unloads) == 1          # unloaded once per pause

    acts.resume_curator(conn, 1)
    cur.step(cl)
    assert qwen.calls                       # working again

    # A pause for some hours ends by itself.
    acts.pause_curator(conn, 1, hours=2)
    calls = len(qwen.calls)
    assert cur.step(cl) == service.PAUSE_CHECK and len(qwen.calls) == calls
    conn.execute("UPDATE kv SET value = json_set(value, '$.until', 1) WHERE key = ?", (service.PAUSE_KEY,))
    assert service.paused(conn) is None and conn.execute("SELECT 1 FROM kv WHERE key = ?", (service.PAUSE_KEY,)).fetchone() is None
    with pytest.raises(acts.Invalid):
        acts.pause_curator(conn, 1, hours=0)


def test_a_pause_wakes_a_sleeping_curator(conn, env, monkeypatch):
    from memories import admin_actions as acts

    cur = Curator()
    cur.conn = conn
    clock = [0.0]
    monkeypatch.setattr("memories.curator.service.time.monotonic", lambda: clock[0])

    def tick(_s):
        clock[0] += 1.0
        if clock[0] == 3.0:
            acts.pause_curator(conn, 1)

    monkeypatch.setattr("memories.curator.service.time.sleep", tick)
    cur.sleep(600)
    assert clock[0] <= 10                   # woke within one check, not after 10 minutes
