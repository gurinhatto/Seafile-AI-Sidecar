"""Story music: the two endpoints, the weekly fetch (archive.org faked) and its schedule."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from memories.music import catalog as cat
from memories.music import fetch


def _login(client, seafile):
    token = seafile.add_user("mu", "pw", "mu@example.com")
    return {"Authorization": f"Token {token}"}


def _music_dir():
    from memories.config import get_settings

    return get_settings().music_dir


def test_catalog_and_track_endpoints(client, seafile):
    h = _login(client, seafile)
    # No folder yet: an empty catalog, not an error.
    r = client.get("/memories/v1/music/catalog", headers=h)
    assert r.status_code == 200 and r.json() == {"tracks": []} and r.headers["cache-control"] == "no-cache"

    d = _music_dir()
    d.mkdir(parents=True)
    written = {"updated": "2026-12-21T03:04:05+00:00", "tracks": [
        {"id": "jazzy-1a2b3c4d", "style": "jazzy", "title": "Penthouse", "artist": "Rico", "license": "CC BY",
         "license_url": "http://creativecommons.org/licenses/by/4.0/", "source": "https://archive.org/details/x",
         "source_id": "x", "seconds": 120, "bytes": 5, "added": "2026-12-21", "extra": "kept"}]}
    (d / "catalog.json").write_text(json.dumps(written))
    (d / "jazzy-1a2b3c4d.mp3").write_bytes(b"ID3xx")
    assert client.get("/memories/v1/music/catalog", headers=h).json() == written  # served unchanged

    r = client.get("/memories/v1/music/jazzy-1a2b3c4d.mp3", headers=h)
    assert r.status_code == 200 and r.content == b"ID3xx"
    assert r.headers["content-type"] == "audio/mpeg" and r.headers["cache-control"] == "private, max-age=86400"

    # Bad ids never reach the disk; a missing file is 404 too.
    (d.parent / "secret.mp3").write_bytes(b"no")
    for bad in ("../secret", "%2e%2e%2fsecret", "..%2fsecret", "JAZZY-1a2b3c4d", "jazzy-1a2b3c4", "jazzy_1a2b3c4d",
                "jazzy-1a2b3c4d.mp3", "jazzy-ffffffff"):
        assert client.get(f"/memories/v1/music/{bad}.mp3", headers=h).status_code == 404, bad

    # Both need a token.
    assert client.get("/memories/v1/music/catalog").status_code == 401
    assert client.get("/memories/v1/music/jazzy-1a2b3c4d.mp3").status_code == 401

    music = client.get("/memories/v1/status", headers=h).json()["music"]
    assert music == {"tracks": 1, "updated": "2026-12-21T03:04:05+00:00"}


@pytest.fixture
def archive(monkeypatch):
    """A fake archive.org: 6 search hits per word (some unfit), one MP3 per item."""
    calls = {"clips": [], "fail": set()}

    def docs(word):
        out = []
        for i in range(6):
            ident = f"{word.replace(' ', '_')}-{i}"
            out.append({"identifier": ident, "title": f"{word} tune {i}", "creator": "Ana",
                        "licenseurl": "http://creativecommons.org/licenses/by/4.0/"})
        out.append({"identifier": f"{word}-nc", "title": "nc", "creator": "B",
                    "licenseurl": "http://creativecommons.org/licenses/by-nc/4.0/"})  # NC: rejected
        out.append({"identifier": f"{word}-live", "title": "Live at the club", "creator": "C",
                    "licenseurl": "http://creativecommons.org/publicdomain/zero/1.0/"})  # gig: rejected
        return out

    def get_json(url):
        if url.startswith(fetch.SEARCH):
            from urllib.parse import parse_qs, urlparse

            q = parse_qs(urlparse(url).query)["q"][0]
            word = q.split('subject:"', 1)[1].split('"', 1)[0]
            return {"response": {"docs": docs(word)}}
        return {"files": [{"name": "a.mp3", "format": "VBR MP3", "length": "130", "size": "2000000", "title": "Song"}]}

    def make_clip(url, dest):
        ident = url.split("/download/", 1)[1].split("/", 1)[0]
        calls["clips"].append(ident)
        if ident in calls["fail"]:
            raise OSError("connection reset")
        with open(dest, "wb") as f:
            f.write(b"ID3" + ident.encode())
        return 120.0

    monkeypatch.setattr(fetch, "get_json", get_json)
    monkeypatch.setattr(fetch, "make_clip", make_clip)
    monkeypatch.setattr(fetch, "PAUSE", 0)
    return calls


def test_fetch_adds_a_few_per_style_up_to_the_limit(tmp_path, archive):
    d = tmp_path / "music"
    assert fetch.run(d, per_style=3, max_per_style=5, styles=["jazzy", "calm"]) == 6
    c = cat.load(d)
    by_style = {s: [t for t in c["tracks"] if t["style"] == s] for s in ("jazzy", "calm")}
    assert len(by_style["jazzy"]) == 3 and len(by_style["calm"]) == 3
    for t in c["tracks"]:
        assert cat.TRACK_ID.match(t["id"]) and (d / f"{t['id']}.mp3").is_file()
        assert t["license"] == "CC BY" and t["source"].startswith("https://archive.org/details/")
        assert "-nc" not in t["source_id"] and "-live" not in t["source_id"]
    assert c["updated"]

    # The next run tops up to the limit, never past it, never the same item twice.
    fetch.run(d, per_style=3, max_per_style=5, styles=["jazzy", "calm"])
    c = cat.load(d)
    assert sum(t["style"] == "jazzy" for t in c["tracks"]) == 5
    assert len({t["source_id"] for t in c["tracks"]}) == len(c["tracks"])
    assert fetch.run(d, per_style=3, max_per_style=5, styles=["jazzy", "calm"]) == 0


def test_failed_download_leaves_no_entry_and_reject_is_remembered(tmp_path, archive):
    d = tmp_path / "music"
    archive["fail"] = {f"jazz-{i}" for i in range(6)} | {f"swing-{i}" for i in range(6)} | \
        {f"bossa_nova-{i}" for i in range(6)}
    assert fetch.run(d, per_style=2, styles=["jazzy"]) == 0
    assert cat.load(d)["tracks"] == [] and list(d.glob("*.mp3")) == []

    archive["fail"] = set()
    fetch.run(d, per_style=1, styles=["jazzy"])
    (t,) = cat.load(d)["tracks"]
    assert fetch.reject(d, t["id"]) and cat.load(d)["tracks"] == [] and not (d / f"{t['id']}.mp3").exists()
    assert t["source_id"] in cat.rejected(d)
    assert not fetch.reject(d, t["id"])
    archive["clips"].clear()
    fetch.run(d, per_style=5, styles=["jazzy"])
    assert t["source_id"] not in archive["clips"]  # never picked again


def test_worker_runs_the_fetch_weekly_in_the_night(env, conn, monkeypatch):
    from memories import worker as worker_mod

    started = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            started.append(cmd)

        def poll(self):
            return 0

    monkeypatch.setattr(worker_mod.subprocess, "Popen", FakeProc)
    w = worker_mod.Worker.__new__(worker_mod.Worker)
    from memories.config import get_settings

    w.settings, w.conn, w.music_proc, w.stop = get_settings(), conn, None, False
    night = datetime(2026, 12, 20, 3, 0)

    assert not w.music_if_due(at=datetime(2026, 12, 20, 14, 0))  # by day: no
    assert w.music_if_due(at=night)                            # first run: the faster start
    assert started[-1][started[-1].index("--per-style") + 1] == "5"
    assert not w.music_if_due(at=night)                        # finished; once a day at most
    assert not w.music_if_due(at=night + timedelta(minutes=5))

    d = w.settings.music_dir
    d.mkdir(parents=True, exist_ok=True)
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    cat.save(d, {"updated": recent, "tracks": [{"id": "calm-00000000", "style": "calm", "source_id": "s"}]})
    assert not w.music_if_due(at=night + timedelta(days=1))    # ran 2 days ago: not due
    cat.save(d, {"updated": (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(),
                 "tracks": [{"id": "calm-00000000", "style": "calm", "source_id": "s"}]})
    assert w.music_if_due(at=night + timedelta(days=2))        # a week on: due, normal size
    assert started[-1][started[-1].index("--per-style") + 1] == "3"
    assert len(started) == 2
