"""Background worker: crawl, index, AI jobs, nightly tasks, story renders.

One process, one thing at a time, so it never starves Seafile:
1. Crawl every CRAWL_INTERVAL_SECONDS, or when the app asks (POST /crawl).
2. Index new files, newest first.
3. AI jobs: new photos first, backfill only when the load average is low.
4. Nightly: re-cluster faces, precompute tomorrow's stories, purge long-missing
   rows, back up the database, check alerts.
5. Story videos, on request: started at once as a separate low-priority process,
   one at a time, while the steps above go on.

If Seafile answers 401 for a user, their token is deleted, they are marked as
needing login and their work pauses until they sign in again.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone

from . import crypto, doctext, suggestions, taglist, trash
from .ai import people as people_mod
from .ai.jobs import AIModels, ensure_jobs, is_idle, reset_running, run_one
from .auth import forget_token
from .config import get_settings
from .db import connect, kv_get, kv_push, kv_set, now
from .indexer.crawler import crawl_user, purge_missing
from .indexer.geo import get_geocoder
from .indexer.process import index_one
from .logs import duration, n, plural
from .music import catalog as music_catalog
from .ops import backup, check_alerts, disk
from .seafile import SeafileAuthError, SeafileClient, SeafileError, SeafileUnavailable
from .stories.builder import build_stories
from .stories.render import next_pending

PROGRESS_EVERY = 60          # seconds between "last minute: ..." lines
QUIET_NOTE_EVERY = 600       # with work waiting but nothing done, say why at most this often
STAGE_WORDS = {"embed": "tagged", "faces": "checked for faces", "aesthetic": "scored", "ocr": "read for text"}
MUSIC_WINDOW_HOURS = 4
MINUTES_KEPT = 60  # the worker's last hour, minute by minute, for the admin page  # the weekly music fetch starts only from NIGHTLY_HOUR to this many hours later

log = logging.getLogger("memories.worker")


def describe_crawl(stats) -> str:
    """CrawlStats -> 'checked 3 libraries: 15 new files, 1 changed, 2 gone'."""
    parts = []
    for count, word in ((stats.added, "new"), (stats.changed, "changed"), (stats.missing, "gone"),
                        (stats.returned, "back")):
        if count:
            parts.append(f"{n(count)} {word}")
    walked = f"checked {plural(stats.repos_walked, 'library', 'libraries')}"
    unchanged = stats.repos_seen - stats.repos_walked - stats.repos_skipped_encrypted
    if unchanged > 0:
        walked += f" ({n(unchanged)} unchanged)"
    line = walked + (": " + ", ".join(parts) + " files" if parts else ": no changes")
    if stats.repos_skipped_encrypted:
        line += f"; skipped {plural(stats.repos_skipped_encrypted, 'encrypted library', 'encrypted libraries')}"
    if stats.errors:
        line += f"; {plural(len(stats.errors), 'error')}: {stats.errors[0][:120]}"
    return line


class Worker:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.conn = connect()
        self.models = AIModels(self.settings)
        self.geocoder = get_geocoder()
        self.stop = False
        self.seafile_down_until = 0.0
        self.music_proc: subprocess.Popen | None = None
        self.render_proc: subprocess.Popen | None = None
        self.import_proc: subprocess.Popen | None = None
        self.import_run: int | None = None
        self.import_not_before = 0.0
        self.render_story: str | None = None
        self.render_started = 0.0
        self.progress_last: dict[str, int] | None = None
        self.progress_at = 0.0
        self.quiet_note_at = 0.0
        self.caught_up = False

    # -- helpers ----------------------------------------------------------------

    def _users(self, user_ids: list[int] | None = None):
        sql = "SELECT id, email, token_enc FROM users WHERE token_enc IS NOT NULL AND needs_login = 0"
        rows = self.conn.execute(sql).fetchall()
        return [r for r in rows if user_ids is None or r["id"] in user_ids]

    def _token(self, user) -> str | None:
        token = crypto.decrypt_token(user["token_enc"])
        if token is None:  # key changed: the user has to sign in again
            forget_token(self.conn, user["id"], needs_login=True)
        return token

    def _seafile_ok(self) -> bool:
        return time.monotonic() >= self.seafile_down_until

    def _seafile_down(self) -> None:
        log.warning("Seafile unreachable; pausing Seafile work for 2 minutes")
        self.seafile_down_until = time.monotonic() + 120

    # -- crawl --------------------------------------------------------------------

    def crawl_if_due(self) -> bool:
        if not self._seafile_ok():
            return False
        last = int(kv_get(self.conn, "last_crawl", "0") or 0)
        requested = [r["user_id"] for r in self.conn.execute("SELECT user_id FROM crawl_requests")]
        due = now() - last >= self.settings.crawl_interval_seconds
        if not due and not requested:
            return False
        targets = None if due else requested
        for user in self._users(targets):
            token = self._token(user)
            if token is None:
                continue
            try:
                with SeafileClient(token) as sf:
                    stats = crawl_user(self.conn, user["id"], sf, force=user["id"] in requested)
                log.info("crawl user %s: %s", user["id"], describe_crawl(stats))
            except SeafileAuthError:
                log.warning("Seafile rejected the stored token of user %s; waiting for a new login", user["id"])
                forget_token(self.conn, user["id"], needs_login=True)
            except SeafileUnavailable:
                self._seafile_down()
                return True
            except Exception:
                log.exception("crawl of user %s failed", user["id"])
        if requested:
            self.conn.execute(
                f"DELETE FROM crawl_requests WHERE user_id IN ({','.join('?' * len(requested))})", requested
            )
        if due:
            kv_set(self.conn, "last_crawl", str(now()))
        return True

    # -- index --------------------------------------------------------------------

    def index_batch(self, limit: int = 20) -> bool:
        if not self._seafile_ok():
            return False
        if disk(self.settings.cache_dir)["free_gb"] < self.settings.min_free_disk_gb:
            log.error("disk almost full: indexing paused")
            return False
        rows = self.conn.execute(
            """SELECT m.* FROM media m JOIN users u ON u.id = m.user_id
               WHERE m.status = 'new' AND u.token_enc IS NOT NULL AND u.needs_login = 0
               ORDER BY m.user_id, m.mtime DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        if not rows:
            return False
        users = {u["id"]: u for u in self._users()}
        clients: dict[int, SeafileClient] = {}
        try:
            for row in rows:
                if self.stop:
                    break
                user = users.get(row["user_id"])
                if user is None:
                    continue
                if user["id"] not in clients:
                    token = self._token(user)
                    if token is None:
                        users.pop(user["id"])
                        continue
                    clients[user["id"]] = SeafileClient(token)
                try:
                    index_one(self.conn, row, clients[user["id"]], self.settings, self.geocoder)
                except SeafileAuthError:
                    forget_token(self.conn, user["id"], needs_login=True)
                    users.pop(user["id"])
                except SeafileUnavailable:
                    self._seafile_down()
                    break
        finally:
            for c in clients.values():
                c.close()
        return True

    # -- AI ------------------------------------------------------------------------

    def ai_step(self, budget_seconds: float = 20.0) -> bool:
        deadline = time.monotonic() + budget_seconds
        did = False
        while not self.stop and time.monotonic() < deadline:
            if not run_one(self.conn, self.models, allow_backfill=is_idle(self.settings.idle_load_threshold)):
                break
            did = True
        return did

    # -- text inside documents ----------------------------------------------------------

    def doc_text_step(self, limit: int = 5) -> bool:
        """Read a few documents for file search. Only when idle: it is the lowest priority work."""
        if self.settings.doc_text_max_mb <= 0 or not self._seafile_ok():
            return False
        if disk(self.settings.cache_dir)["free_gb"] < self.settings.min_free_disk_gb:
            return False
        rows = doctext.pending(self.conn, self.settings.doc_text_max_mb << 20, limit)
        if not rows:
            return False
        users = {u["id"]: u for u in self._users()}
        clients: dict[int, SeafileClient] = {}
        try:
            for f in rows:
                if self.stop:
                    break
                user = users.get(f["user_id"])
                if user is None:
                    continue
                if user["id"] not in clients:
                    token = self._token(user)
                    if token is None:
                        users.pop(user["id"])
                        continue
                    clients[user["id"]] = SeafileClient(token)
                try:
                    doctext.read_one(self.conn, f, clients[user["id"]])
                except SeafileAuthError:
                    forget_token(self.conn, user["id"], needs_login=True)
                    users.pop(user["id"])
                except SeafileUnavailable:
                    self._seafile_down()
                    break
                except SeafileError as e:  # gone since the crawl, or no permission: try again later
                    doctext.store(self.conn, f, "error", error=str(e)[:300])
        finally:
            for c in clients.values():
                c.close()
        return True

    # -- recycle bin -------------------------------------------------------------------

    def purge_trash(self) -> int:
        """Delete the apps' expired bin folders (opt-in: TRASH_PURGE_DAYS)."""
        if not self._seafile_ok():
            return 0
        deleted = 0
        for user in self._users():
            token = self._token(user)
            if token is None:
                continue
            repos = [r["repo_id"] for r in self.conn.execute(
                "SELECT repo_id FROM repos WHERE user_id = ? AND encrypted = 0", (user["id"],))]
            try:
                with SeafileClient(token) as sf:
                    for rid in repos:
                        done = trash.purge_repo(sf, rid, self.settings.trash_purge_days)
                        if done:
                            log.info("purged %d expired bin folders in library %s", len(done), rid)
                        deleted += len(done)
            except SeafileAuthError:
                forget_token(self.conn, user["id"], needs_login=True)
            except SeafileUnavailable:
                self._seafile_down()
                break
        return deleted

    # -- nightly ---------------------------------------------------------------------

    def nightly_if_due(self) -> None:
        today = date.today().isoformat()
        if datetime.now().hour < self.settings.nightly_hour or kv_get(self.conn, "nightly_date") == today:
            return
        log.info("nightly tasks start")
        tomorrow = date.today() + timedelta(days=1)
        user_ids = [r["id"] for r in self.conn.execute("SELECT id FROM users")]
        if "faces" in self.models.enabled_stages():
            for uid in user_ids:
                try:
                    log.info("recluster user %s: %s", uid, people_mod.recluster(self.conn, uid, self.settings.face_assign_similarity))
                except Exception:
                    log.exception("recluster of user %s failed", uid)
        for uid in user_ids:
            for d in (date.today(), tomorrow):
                try:
                    build_stories(self.conn, uid, d)
                    kv_set(self.conn, f"stories_built:{uid}:{d.isoformat()}", str(now()))
                except Exception:
                    log.exception("stories for user %s on %s failed", uid, d)
            try:
                suggestions.warm(self.conn, uid)  # runs after midnight: cache for the day starting now
            except Exception:
                log.exception("suggestions for user %s failed", uid)
        self.conn.execute("DELETE FROM kv WHERE key LIKE 'stories_built:%' AND CAST(value AS INTEGER) < ?", (now() - 7 * 86400,))
        log.info("purged %d long-missing items", purge_missing(self.conn))
        people_mod.purge_redirects(self.conn)
        if self.settings.trash_purge_days > 0:
            self.purge_trash()
        try:
            backup(self.settings)
        except Exception:
            log.exception("backup failed")
        kv_set(self.conn, "nightly_date", today)
        log.info("nightly tasks done")

    # -- progress in the log -------------------------------------------------------------

    def counts(self) -> dict[str, int]:
        c: dict[str, int] = {}
        for r in self.conn.execute("SELECT status, COUNT(*) AS n FROM media GROUP BY status"):
            c[f"media_{r['status']}"] = r["n"]
        for r in self.conn.execute("SELECT stage, status, COUNT(*) AS n FROM jobs GROUP BY stage, status"):
            c[f"{r['stage']}_{r['status']}"] = r["n"]
        for r in self.conn.execute("SELECT status, COUNT(*) AS n FROM file_text GROUP BY status"):
            c[f"doc_{r['status']}"] = r["n"]
        return c

    def record_minute(self, c: dict[str, int], delta) -> None:
        """One entry a minute for the admin page's last hour (kv worker_minutes)."""
        kv_push(self.conn, "worker_minutes", {
            "at": now(),
            "indexed": delta("media_indexed"),
            "ai": {stage: delta(f"{stage}_done") for stage in STAGE_WORDS if delta(f"{stage}_done")},
            "docs": delta("doc_done") + delta("doc_skipped"),
            "failed": sum(delta(k) for k in c if k.endswith("_error")),
            "waiting_index": c.get("media_new", 0),
            "waiting_ai": sum(v for k, v in c.items() if k.split("_")[0] in STAGE_WORDS and k.endswith("_pending")),
            "idle": is_idle(self.settings.idle_load_threshold),
            "seafile_down": time.monotonic() < self.seafile_down_until,
        }, keep=MINUTES_KEPT)

    def log_progress(self, force: bool = False) -> str | None:
        """Every minute, one line on what got done and what is waiting. Returns the line."""
        t = time.monotonic()
        if not force and t - self.progress_at < PROGRESS_EVERY:
            return None
        self.progress_at = t
        c = self.counts()
        last, self.progress_last = self.progress_last, c
        if last is None:
            return None  # the first look only sets the baseline

        def delta(key: str) -> int:
            return max(0, c.get(key, 0) - last.get(key, 0))

        try:
            self.record_minute(c, delta)
        except Exception:
            log.exception("could not record the minute for the admin page")

        done = []
        if delta("media_indexed"):
            done.append(f"{plural(delta('media_indexed'), 'photo')} and videos indexed")
        for stage, words in STAGE_WORDS.items():
            if delta(f"{stage}_done"):
                done.append(f"{n(delta(f'{stage}_done'))} {words}")
        docs = delta("doc_done") + delta("doc_skipped")
        if docs:
            done.append(f"{plural(docs, 'document')} read for file search")
        failed = sum(delta(k) for k in c if k.endswith("_error"))
        if failed:
            done.append(f"{n(failed)} failed (see the warnings above)")

        to_index = c.get("media_new", 0)
        ai_waiting = sum(v for k, v in c.items() if k.split("_")[0] in STAGE_WORDS and k.endswith("_pending"))
        waiting = []
        if to_index:
            waiting.append(f"{n(to_index)} to index")
        if ai_waiting:
            waiting.append(f"{n(ai_waiting)} AI jobs")
        tail = f" | waiting: {', '.join(waiting)}" if waiting else " | all caught up"

        if done:
            self.caught_up = not waiting
            line = "last minute: " + ", ".join(done) + tail
        elif not waiting:
            if self.caught_up:
                return None
            self.caught_up = True
            line = "all caught up: nothing to index or analyse"
        else:
            self.caught_up = False
            if t - self.quiet_note_at < QUIET_NOTE_EVERY:
                return None
            self.quiet_note_at = t
            why = []
            if time.monotonic() < self.seafile_down_until:
                why.append("Seafile is unreachable")
            if not is_idle(self.settings.idle_load_threshold):
                why.append("the Pi is busy (old photos are only analysed when it is idle)")
            line = (f"nothing done in the last minute{tail}"
                    + (f" ({'; '.join(why)})" if why else ""))
        log.info(line)
        return line

    # -- story music (weekly) ---------------------------------------------------------

    def music_command(self, first_run: bool) -> list[str]:
        s = self.settings
        per = s.music_first_per_style if first_run else s.music_per_style
        return [sys.executable, "-m", "memories.music.fetch", "--dir", str(s.music_dir),
                "--per-style", str(per), "--max-per-style", str(s.music_max_per_style)]

    def music_if_due(self, at: datetime | None = None) -> bool:
        """Start the music fetch once a week in the nightly window, as a separate low-priority
        process: it is mostly waiting on archive.org, so indexing goes on meanwhile.
        Returns True when it started one."""
        s = self.settings
        if self.music_proc is not None:
            rc = self.music_proc.poll()
            if rc is None:
                return False
            summary = music_catalog.summary(s.music_dir)
            log.info("music fetch finished (exit %s): %d tracks", rc, summary["tracks"])
            self.music_proc = None
            return False
        if not s.music_enabled:
            return False
        at = at or datetime.now()
        if not (s.nightly_hour <= at.hour < s.nightly_hour + MUSIC_WINDOW_HOURS):
            return False
        today = at.date().isoformat()
        if kv_get(self.conn, "music_tried") == today:
            return False  # at most one try a day, even when a run fails
        catalog = music_catalog.load(s.music_dir)
        updated = catalog.get("updated")
        if updated:
            try:
                last = datetime.fromisoformat(updated)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - last < timedelta(days=s.music_every_days):
                    return False
            except ValueError:
                pass
        kv_set(self.conn, "music_tried", today)
        cmd = self.music_command(first_run=not catalog["tracks"])
        log.info("music fetch start: %s", " ".join(cmd[1:]))
        self.music_proc = subprocess.Popen(cmd, preexec_fn=lambda: os.nice(10))
        return True

    def stop_music(self) -> None:
        if self.music_proc is not None and self.music_proc.poll() is None:
            self.music_proc.terminate()  # safe: the catalog is saved after every track
            try:
                self.music_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.music_proc.kill()

    # -- tasks asked for on the admin page -------------------------------------------------

    TASK_KINDS = ("crawl", "stories", "recluster", "backup", "music")

    def admin_task_step(self) -> bool:
        """Carry out the oldest task asked for on the admin page. Returns True when one ran."""
        task = self.conn.execute("SELECT * FROM admin_tasks WHERE status = 'pending' ORDER BY id LIMIT 1").fetchone()
        if task is None:
            return False
        self.conn.execute("UPDATE admin_tasks SET status = 'running', started_at = ? WHERE id = ?", (now(), task["id"]))
        started = time.monotonic()
        try:
            result, status = self.run_admin_task(task), "done"
        except Exception as e:
            log.exception("admin task %s failed", task["kind"])
            result, status = f"{type(e).__name__}: {e}"[:500], "error"
        self.conn.execute("UPDATE admin_tasks SET status = ?, result = ?, finished_at = ? WHERE id = ?",
                          (status, result, now(), task["id"]))
        log.info("admin task %s%s: %s in %s: %s", task["kind"],
                 f" for user {task['user_id']}" if task["user_id"] else "", status,
                 duration(time.monotonic() - started), result)
        return True

    def run_admin_task(self, task) -> str:
        kind, args = task["kind"], json.loads(task["args"] or "{}")
        users = [task["user_id"]] if task["user_id"] else [r["id"] for r in self.conn.execute("SELECT id FROM users")]
        if kind == "crawl":
            for uid in users:
                self.conn.execute(
                    "INSERT INTO crawl_requests (user_id, requested_at) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET requested_at = excluded.requested_at", (uid, now()))
            return f"Seafile scan asked for {plural(len(users), 'user')}"
        if kind == "stories":
            days = max(1, min(14, int(args.get("days", 2))))
            built = 0
            for uid in users:
                for k in range(days):
                    d = date.today() + timedelta(days=k)
                    built += len(build_stories(self.conn, uid, d))
                    kv_set(self.conn, f"stories_built:{uid}:{d.isoformat()}", str(now()))
            return f"{plural(built, 'story', 'stories')} built for {plural(days, 'day')}"
        if kind == "recluster":
            out = [people_mod.recluster(self.conn, uid, self.settings.face_assign_similarity) for uid in users]
            return "; ".join(f"{o['faces']} faces in {o['clusters']} groups, {o['new_people']} new people" for o in out) or "no users"
        if kind == "backup":
            return f"written to {backup(self.settings).name}"
        if kind == "music":
            if self.music_proc is not None and self.music_proc.poll() is None:
                return "already running"
            catalog = music_catalog.load(self.settings.music_dir)
            self.music_proc = subprocess.Popen(self.music_command(first_run=not catalog["tracks"]),
                                               preexec_fn=lambda: os.nice(10))
            return "music fetch started (it runs in the background; see the log)"
        raise ValueError(f"unknown task {kind}")

    # -- story videos ---------------------------------------------------------------------

    def render_command(self, story_id: str) -> list[str]:
        return [sys.executable, "-m", "memories", "render", story_id]

    def render_step(self) -> bool:
        """A video the person asked for is not background work: start it at once, whatever
        else is queued, as a separate low-priority process, one at a time. Returns True
        when one finished or started."""
        did = False
        if self.render_proc is not None:
            rc = self.render_proc.poll()
            if rc is None:
                return False
            self._render_finished(rc)
            did = True
        job = next_pending(self.conn)
        if job is None:
            return did
        sid = job["story_id"]
        self.conn.execute("UPDATE story_renders SET status = 'running', updated_at = ? WHERE story_id = ?", (now(), sid))
        waiting = self.conn.execute("SELECT COUNT(*) FROM story_renders WHERE status = 'pending'").fetchone()[0]
        try:
            self.render_proc = subprocess.Popen(self.render_command(sid), preexec_fn=lambda: os.nice(15))
        except OSError as e:
            self.conn.execute("UPDATE story_renders SET status = 'error', error = ?, updated_at = ? WHERE story_id = ?",
                              (f"could not start: {e}"[:500], now(), sid))
            log.error("story video %s could not start: %s", sid, e)
            return True
        self.render_story, self.render_started = sid, time.monotonic()
        log.info("story video %s: started%s", sid, f" ({n(waiting)} more waiting)" if waiting else "")
        return True

    def _render_finished(self, rc: int) -> None:
        sid, took = self.render_story, duration(time.monotonic() - self.render_started)
        self.render_proc, self.render_story = None, None
        row = self.conn.execute("SELECT status, error, music FROM story_renders WHERE story_id = ?", (sid,)).fetchone()
        status, error = (row["status"], row["error"]) if row else ("gone", "the request was removed")
        if status == "running":  # the process died before writing its result
            status, error = "error", f"render process ended with code {rc}"
            self.conn.execute("UPDATE story_renders SET status = 'error', error = ?, updated_at = ? WHERE story_id = ?",
                              (error, now(), sid))
        if status == "done":
            log.info("story video %s: done in %s, %s", sid, took,
                     f"song {row['music']}" if row["music"] else "no music (the music folder is empty)")
        else:
            log.warning("story video %s: failed after %s: %s", sid, took, error)

    def stop_render(self) -> None:
        if self.render_proc is not None and self.render_proc.poll() is None:
            self.render_proc.terminate()  # the request goes back to pending at the next start
            try:
                self.render_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.render_proc.kill()

    # -- OneDrive import (admin console) ---------------------------------------------------

    def import_step(self) -> None:
        """Start the import process when a run wants to go on; it runs on its own (one at a
        time, low priority) and keeps its state in the database."""
        if self.import_proc is not None:
            rc = self.import_proc.poll()
            if rc is None:
                return
            if rc:
                log.warning("OneDrive import %s: its process ended with code %s", self.import_run, rc)
                self.import_not_before = time.monotonic() + 60   # no tight restart loop
            self.import_proc, self.import_run = None, None
            return  # look again at the next pass (the run may have paused itself)
        if time.monotonic() < self.import_not_before:
            return
        row = self.conn.execute(
            # Every run not yet settled: to go on, to resume, or to carry out a pause or a cancel
            # (the process records it and ends, also after a worker restart).
            """SELECT id FROM import_runs WHERE status IN ('planning', 'running', 'paused')
               AND NOT (status = 'paused' AND want = 'pause') ORDER BY id LIMIT 1""").fetchone()
        if row is None:
            return
        self.import_proc = subprocess.Popen(self.import_command(row["id"]), preexec_fn=lambda: os.nice(10))
        self.import_run = row["id"]
        log.info("OneDrive import %s: process started", row["id"])

    def import_command(self, run_id: int) -> list[str]:
        return [sys.executable, "-m", "memories", "import", str(run_id)]

    def stop_import(self) -> None:
        if self.import_proc is not None and self.import_proc.poll() is None:
            self.import_proc.terminate()  # it stops rclone and resumes at the next start
            try:
                self.import_proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.import_proc.kill()

    # -- main loop ----------------------------------------------------------------------

    def run(self) -> None:
        n = reset_running(self.conn)
        if n:
            log.info("resumed %d interrupted jobs", n)
        self.conn.execute("UPDATE story_renders SET status = 'pending' WHERE status = 'running'")
        stages = self.models.enabled_stages()
        log.info("worker started; AI stages enabled: %s", stages or "none (no models found)")
        added = ensure_jobs(self.conn, self.settings, stages)
        if added:
            log.info("queued %d AI jobs for photos indexed before their model was installed", added)
        last_alert_check = 0.0
        tags_dirty, last_tags = True, 0.0
        while not self.stop:
            kv_set(self.conn, "worker_heartbeat", str(now()))
            did = self.crawl_if_due()
            did = self.index_batch() or did
            tags_dirty = tags_dirty or did
            if not did:
                did = self.ai_step()
                tags_dirty = tags_dirty or did
            # The /tags count table: after crawls (deletions), indexing and tagging, at most once a minute.
            if tags_dirty and (not did or time.monotonic() - last_tags > 60):
                try:
                    taglist.recompute_all(self.conn)
                except Exception:
                    log.exception("tag counts failed")
                tags_dirty, last_tags = False, time.monotonic()
            try:
                did = self.admin_task_step() or did
            except Exception:
                log.exception("admin task step failed")
            try:
                self.render_step()  # not counted as work done: the other steps keep their pace
            except Exception:
                log.exception("story video step failed")
            try:
                self.import_step()
            except Exception:
                log.exception("OneDrive import step failed")
            if not did and is_idle(self.settings.idle_load_threshold):
                did = self.doc_text_step()
            self.nightly_if_due()
            try:
                self.log_progress()
            except Exception:
                log.exception("progress line failed")
            try:
                self.music_if_due()
            except Exception:
                log.exception("music fetch could not start")
            if time.monotonic() - last_alert_check > 600:
                check_alerts(self.conn, self.settings)
                last_alert_check = time.monotonic()
            if not did:
                for _ in range(10):
                    if self.stop:
                        break
                    time.sleep(0.5)
        self.stop_music()
        self.stop_render()
        self.stop_import()
        log.info("worker stopped")


def main() -> None:
    w = Worker()

    def _stop(*_):
        w.stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    w.run()
