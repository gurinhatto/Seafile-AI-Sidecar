"""The curator service: small batches, at night, and by day only while the Pi is idle.

Loop:
0. Paused from the admin page (kv 'curator_paused', optionally until a time): it does
   nothing and asks Ollama to unload the model, so its memory is free; the job already
   running finishes first.
1. Outside LLM_WINDOW, with LLM_IDLE on (the default), it works at a lower priority than at
   night: only once the board has stayed under LLM_IDLE_MAX_CPU (25%) for LLM_IDLE_AFTER
   (10 minutes), LLM_IDLE_BATCH_SIZE jobs (1) at a time, LLM_IDLE_BATCH_PAUSE (3 minutes)
   apart, optionally with fewer threads (LLM_IDLE_THREADS). Any activity above that limit
   stops it after the current job and the 10 minutes start again. With LLM_IDLE off it
   sleeps until the window opens.
2. Busy board (CPU >= LLM_MAX_CPU, memory below LLM_MIN_FREE_MB, the chip at
   LLM_MAX_TEMP_C, or a OneDrive import listing or copying, unless LLM_WAIT_FOR_IMPORT=0): hibernate for LLM_HIBERNATE_SECONDS, then look again.
3. Otherwise plan the queue (hourly), run one batch of LLM_BATCH_SIZE jobs,
   checking the board again before each job, then rest LLM_BATCH_PAUSE seconds
   so the chip cools and Seafile gets the CPU back.

The board is measured between jobs, when the model is not answering, so the
model's own load does not count; what is left is Seafile, the worker and the rest.
A job interrupted (restart, model server down) goes back to the queue unchanged.
Its state is kept in kv 'curator_state' for GET /status.

On Ollama, a missing LLM_MODEL is downloaded first (LLM_AUTO_PULL, on by default),
whatever the time: it costs network, not CPU.
"""

from __future__ import annotations

import json
import logging
import signal
import sqlite3
import time
from datetime import datetime

from ..config import Settings, get_settings
from ..db import connect, kv_get, kv_push, kv_set, now
from ..logs import duration, n
from . import guard, queue
from .llm import LlmBadAnswer, LlmClient, LlmUnavailable
from .tasks import TASKS

log = logging.getLogger("memories.curator")

PLAN_EVERY = 3600
IDLE_SLEEP = 300
IDLE_CHECK = 60  # outside the window: how often to look whether the Pi is idle
RECENT_KEPT = 40  # finished jobs kept for the admin page


KIND_PLURAL = {"caption": "captions", "story": "story titles", "person": "album titles"}


def describe_job(job) -> str:
    """'caption for photo 1234', 'title for story story_ab12', 'album title for person 12'."""
    kind, target = job["kind"], job["target"]
    if kind == "caption":
        return f"caption for photo {target}"
    if kind == "story":
        return f"title for story {target}"
    if kind == "person":
        return f"album title for person {target}"
    return f"{kind} {target}"



PAUSE_KEY = "curator_paused"   # set from the admin page: {"at", "by", "until"}
PAUSE_CHECK = 30                # while paused: how often to look whether it was resumed


def paused(conn) -> dict | None:
    """The admin's pause, or None. A pause whose 'until' has passed is over (and removed)."""
    raw = kv_get(conn, PAUSE_KEY)
    if not raw:
        return None
    try:
        p = json.loads(raw)
    except ValueError:
        p = {}
    if p.get("until") and p["until"] <= now():
        conn.execute("DELETE FROM kv WHERE key = ?", (PAUSE_KEY,))
        return None
    return p


def importing(conn) -> str | None:
    """A OneDrive import under way (a paused one does not count): Seafile needs the CPU and the disk."""
    try:
        row = conn.execute("SELECT id FROM import_runs WHERE status IN ('planning', 'running') ORDER BY id LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None              # the table is not there yet (migrations not run)
    return f"OneDrive import {row[0]} is running" if row else None

class Mode:
    """How hard the curator works: at night (the window) or by day while the Pi is idle."""

    def __init__(self, name: str, max_cpu: float, batch_size: int, pause: int, threads: int | None) -> None:
        self.name, self.max_cpu, self.batch_size, self.pause, self.threads = name, max_cpu, batch_size, pause, threads


class Curator:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.conn = connect()
        self.stop = False
        self.window = guard.parse_window(self.settings.llm_window)
        self.last_plan = 0.0
        self._state = ""
        self.done_since_start = 0
        self.model_ready = False
        self.idle_since: float | None = None  # clock() when the board was first seen idle
        self.unloaded = False                 # the model was unloaded for the current pause
        self.clock = time.monotonic
        self.now = datetime.now  # wall clock, for the window (replaceable in tests)
        self.mode: Mode | None = None

    # -- state -------------------------------------------------------------------------

    def set_state(self, state: str, reason: str | None = None) -> None:
        kv_set(self.conn, "curator_state", json.dumps({
            "state": state, "reason": reason, "at": now(), "model": self.settings.llm_model,
            "window": self.settings.llm_window, "done": self.done_since_start,
            "mode": self.mode.name if self.mode else None,
        }))
        if state != self._state:
            log.info("now %s%s", state, f": {reason}" if reason else "")
            self._state = state

    def remember(self, job, seconds: float, error: str | None) -> None:
        """The last jobs, with how long each took, for the admin page (kv curator_recent)."""
        try:
            kv_push(self.conn, "curator_recent", {
                "at": now(), "kind": job["kind"], "job": describe_job(job), "seconds": round(seconds, 1),
                "ok": error is None, "error": error, "mode": self.mode.name if self.mode else None,
            }, keep=RECENT_KEPT)
        except Exception:
            log.exception("could not record the job for the admin page")

    def sleep(self, seconds: float) -> None:
        """Sleep, waking early when the admin pauses or resumes the curator."""
        end = time.monotonic() + seconds
        was = kv_get(self.conn, PAUSE_KEY)
        look = time.monotonic() + 5
        while not self.stop and time.monotonic() < end:
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))
            if time.monotonic() >= look:
                look = time.monotonic() + 5
                if kv_get(self.conn, PAUSE_KEY) != was:
                    return

    # -- one job ------------------------------------------------------------------------

    def run_job(self, llm: LlmClient, job) -> bool:
        """Run a job. False when the model server is unreachable (the job is left pending)."""
        self.conn.execute("UPDATE llm_jobs SET status = 'running', updated_at = ? WHERE id = ?", (now(), job["id"]))
        started = time.monotonic()
        try:
            TASKS[job["kind"]](self.conn, llm, self.settings, job)
        except LlmUnavailable as e:
            self.conn.execute("UPDATE llm_jobs SET status = 'pending', updated_at = ? WHERE id = ?", (now(), job["id"]))
            self.set_state("waiting for the model server", str(e))
            if "not found" in str(e):
                self.model_ready = False  # removed from the server: download it again
            return False
        except Exception as e:
            attempts = job["attempts"] + 1
            status = "error" if attempts >= self.settings.max_job_attempts else "pending"
            log.warning("%s failed (attempt %d of %d): %s", describe_job(job), attempts,
                        self.settings.max_job_attempts, e)
            self.remember(job, time.monotonic() - started, f"{type(e).__name__}: {e}"[:200])
            self.conn.execute(
                "UPDATE llm_jobs SET status = ?, attempts = ?, error = ?, updated_at = ? WHERE id = ?",
                (status, attempts, f"{type(e).__name__}: {e}"[:500], now(), job["id"]),
            )
            return True
        self.conn.execute("UPDATE llm_jobs SET status = 'done', error = NULL, updated_at = ? WHERE id = ?",
                          (now(), job["id"]))
        self.done_since_start += 1
        self.remember(job, time.monotonic() - started, None)
        left = self.conn.execute("SELECT COUNT(*) FROM llm_jobs WHERE kind = ? AND status = 'pending'",
                                 (job["kind"],)).fetchone()[0]
        log.info("%s done in %s | %s %s left", describe_job(job), duration(time.monotonic() - started), n(left),
                 KIND_PLURAL.get(job["kind"], job["kind"]))
        return True

    # -- the model -------------------------------------------------------------------------

    def ensure_model(self, llm: LlmClient) -> float | None:
        """Make sure LLM_MODEL is on the server, downloading it if needed (any time of day:
        it costs network, not CPU, and the model is then ready when the window opens).
        Returns how long to wait, or None when the model is ready."""
        s = self.settings
        try:
            installed = llm.model_installed()
        except LlmUnavailable as e:
            self.set_state("waiting for the model server", str(e))
            return 60.0
        if installed is None or installed:  # None: not Ollama, the server has its own model
            self.model_ready = True
            return None
        if not s.llm_auto_pull:
            self.set_state("waiting for the model", f"run: docker compose exec llm ollama pull {s.llm_model}")
            return float(IDLE_SLEEP)
        self.set_state("downloading the model", s.llm_model)
        last = {"pct": -10, "status": ""}

        def progress(status: str, completed, total) -> None:
            if total and completed is not None:
                pct = int(100 * completed / total)
                if pct >= last["pct"] + 10 or (status != last["status"] and pct == 100):
                    log.info("downloading %s: %s %d%% of %.1f GB", s.llm_model, status, pct, total / 1e9)
                    self.set_state("downloading the model", f"{s.llm_model}: {pct}% of {total / 1e9:.1f} GB")
                    last["pct"] = pct
            elif status != last["status"]:
                log.info("downloading %s: %s", s.llm_model, status)
            if status != last["status"]:
                last["status"] = status
                if total:
                    last["pct"] = -10  # a new layer starts at 0%

        try:
            llm.pull(progress)
        except (LlmUnavailable, LlmBadAnswer) as e:
            self.set_state("model download failed", f"{e}; retrying in {IDLE_SLEEP // 60} minutes")
            return float(IDLE_SLEEP)
        log.info("model %s downloaded", s.llm_model)
        self.model_ready = True
        return None

    # -- one pass of the loop -----------------------------------------------------------

    def night_mode(self) -> Mode:
        s = self.settings
        return Mode("night", s.llm_max_cpu, s.llm_batch_size, s.llm_batch_pause, None)

    def idle_mode(self) -> Mode:
        s = self.settings
        return Mode("idle", s.llm_idle_max_cpu, max(1, s.llm_idle_batch_size), s.llm_idle_batch_pause,
                    s.llm_idle_threads or None)

    def busy(self, mode: Mode) -> str | None:
        s = self.settings
        if s.llm_wait_for_import:
            reason = importing(self.conn)
            if reason:
                return reason
        if mode.name == "night":
            return guard.busy_reason(s)
        return guard.busy_reason(s, max_cpu=mode.max_cpu)

    def step(self, llm: LlmClient, at: datetime | None = None) -> float:
        """Do what is due now. Returns how long to sleep before the next step."""
        s = self.settings
        at = at or self.now()
        pause = paused(self.conn)
        if pause:
            if not self.unloaded:
                self.unloaded = True
                if llm.unload():
                    log.info("paused from the admin page: the model is unloaded from memory")
            until = pause.get("until")
            self.mode = None
            self.set_state("paused", "from the admin page" + (f" until {datetime.fromtimestamp(until):%a %H:%M}" if until else ""))
            return float(PAUSE_CHECK)
        self.unloaded = False
        if not self.model_ready:
            wait = self.ensure_model(llm)
            if wait is not None:
                return wait
        if guard.in_window(self.window, at):
            self.mode = self.night_mode()
            self.idle_since = None
            reason = self.busy(self.mode)
            if reason:
                self.set_state("hibernating", reason)
                return float(s.llm_hibernate_seconds)
        else:
            until = guard.seconds_until_window(self.window, at)
            if not s.llm_idle:
                self.mode = None
                self.set_state("sleeping", f"outside {s.llm_window}")
                return min(until, 600.0)
            self.mode = self.idle_mode()
            reason = self.busy(self.mode)
            if reason:
                self.idle_since = None
                self.set_state("sleeping", f"outside {s.llm_window}, waiting for an idle Pi: {reason}")
                return max(1.0, min(until, float(IDLE_CHECK)))
            if self.idle_since is None:
                self.idle_since = self.clock()
            idle_for = self.clock() - self.idle_since
            if idle_for < s.llm_idle_after:
                self.set_state("sleeping", f"outside {s.llm_window}, Pi idle for {idle_for / 60:.0f} of "
                                           f"{s.llm_idle_after / 60:.0f} minutes")
                return max(1.0, min(until, float(IDLE_CHECK), s.llm_idle_after - idle_for))
        mode = self.mode
        llm.threads = mode.threads
        plan_asked = kv_get(self.conn, "curator_plan_now")  # "Plan now" on the admin page
        if plan_asked or time.monotonic() - self.last_plan > PLAN_EVERY or self.last_plan == 0:
            if plan_asked:
                self.conn.execute("DELETE FROM kv WHERE key = 'curator_plan_now'")
            planned = queue.plan(self.conn, s)
            added = ", ".join(f"{n(v)} {KIND_PLURAL.get(k, k)}" for k, v in planned.items() if v)
            log.info("added to the queue: %s", added or "nothing new")
            self.last_plan = time.monotonic()
        batch = queue.pick(self.conn, s, mode.batch_size)
        kv_set(self.conn, "curator_batch", json.dumps({"at": now(), "mode": mode.name, "ids": [j["id"] for j in batch]}))
        if not batch:
            self.set_state("idle", "nothing to do")
            return float(IDLE_SLEEP)
        self.set_state("working", None if mode.name == "night" else "while the Pi is idle")
        for i, job in enumerate(batch):
            if self.stop:
                break
            if i and paused(self.conn):
                return 0.0  # paused from the admin page: the next step says so
            if i:  # the first job was just checked
                if guard.in_window(self.window, self.now()) != (mode.name == "night"):
                    break  # the window opened or closed: the next step picks the mode
                reason = self.busy(mode)
                if reason:
                    if mode.name == "idle":
                        self.idle_since = None
                        self.set_state("sleeping", f"outside {s.llm_window}, waiting for an idle Pi: {reason}")
                        return float(IDLE_CHECK)
                    self.set_state("hibernating", reason)
                    return float(s.llm_hibernate_seconds)
            if not self.run_job(llm, job):
                return float(IDLE_SLEEP)
        self.set_state("resting", "between batches" if mode.name == "night" else "between photos, Pi idle")
        return float(mode.pause)

    def run(self) -> None:
        s = self.settings
        resumed = queue.reset_running(self.conn)
        if resumed:
            log.info("resumed %d interrupted jobs", resumed)
        if not s.llm_url:
            log.warning("LLM_URL is not set: the curator has nothing to talk to and stays idle")
            while not self.stop:
                self.set_state("off", "LLM_URL is not set")
                self.sleep(3600)
            return
        log.info("started: model %s at %s, window %s, hibernates at %.0f%% CPU; %s",
                 s.llm_model, s.llm_url, s.llm_window, s.llm_max_cpu,
                 f"outside the window only after {s.llm_idle_after}s under {s.llm_idle_max_cpu:.0f}% CPU"
                 if s.llm_idle else "nothing outside the window")
        llm = LlmClient(s)
        try:
            while not self.stop:
                try:
                    wait = self.step(llm)
                except Exception:
                    log.exception("curator step failed")
                    wait = float(IDLE_SLEEP)
                self.sleep(wait)
        finally:
            llm.close()
        log.info("stopped")


def main() -> None:
    c = Curator()

    def _stop(*_):
        c.stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    c.run()
