"""Background worker: crawl, index, AI jobs, nightly tasks, story renders.

One process, one thing at a time, so it never starves Seafile:
1. Crawl every CRAWL_INTERVAL_SECONDS, or when the app asks (POST /crawl).
2. Index new files, newest first.
3. AI jobs: new photos first, backfill only when the load average is low.
4. Nightly: re-cluster faces, precompute tomorrow's stories, purge long-missing
   rows, back up the database, check alerts.
5. Story videos, on request, when idle.

If Seafile answers 401 for a user, their token is deleted, they are marked as
needing login and their work pauses until they sign in again.
"""

from __future__ import annotations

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
from .db import connect, kv_get, kv_set, now
from .indexer.crawler import crawl_user, purge_missing
from .indexer.geo import get_geocoder
from .indexer.process import index_one
from .music import catalog as music_catalog
from .ops import backup, check_alerts, disk
from .seafile import SeafileAuthError, SeafileClient, SeafileError, SeafileUnavailable
from .stories.builder import build_stories
from .stories.render import run_pending_render

MUSIC_WINDOW_HOURS = 4  # the weekly music fetch starts only from NIGHTLY_HOUR to this many hours later

log = logging.getLogger("memories.worker")


class Worker:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.conn = connect()
        self.models = AIModels(self.settings)
        self.geocoder = get_geocoder()
        self.stop = False
        self.seafile_down_until = 0.0
        self.music_proc: subprocess.Popen | None = None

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
                log.info("crawl user %s: %s", user["id"], stats)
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
        if self.settings.trash_purge_days > 0:
            self.purge_trash()
        try:
            backup(self.settings)
        except Exception:
            log.exception("backup failed")
        kv_set(self.conn, "nightly_date", today)
        log.info("nightly tasks done")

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
            if not did and is_idle(self.settings.idle_load_threshold):
                did = run_pending_render(self.conn, self.settings)
            if not did and is_idle(self.settings.idle_load_threshold):
                did = self.doc_text_step()
            self.nightly_if_due()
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
        log.info("worker stopped")


def main() -> None:
    w = Worker()

    def _stop(*_):
        w.stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    w.run()
