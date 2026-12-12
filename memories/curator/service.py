"""The curator service: small batches, at night, only while the board has room.

Loop:
1. Outside LLM_WINDOW: sleep until it opens.
2. Busy board (CPU >= LLM_MAX_CPU, memory below LLM_MIN_FREE_MB, or the chip at
   LLM_MAX_TEMP_C): hibernate for LLM_HIBERNATE_SECONDS, then look again.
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
import time
from datetime import datetime

from ..config import Settings, get_settings
from ..db import connect, kv_set, now
from . import guard, queue
from .llm import LlmBadAnswer, LlmClient, LlmUnavailable
from .tasks import TASKS

log = logging.getLogger("memories.curator")

PLAN_EVERY = 3600
IDLE_SLEEP = 300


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

    # -- state -------------------------------------------------------------------------

    def set_state(self, state: str, reason: str | None = None) -> None:
        kv_set(self.conn, "curator_state", json.dumps({
            "state": state, "reason": reason, "at": now(), "model": self.settings.llm_model,
            "window": self.settings.llm_window, "done": self.done_since_start,
        }))
        if state != self._state:
            log.info("curator %s%s", state, f": {reason}" if reason else "")
            self._state = state

    def sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self.stop and time.monotonic() < end:
            time.sleep(min(1.0, max(0.0, end - time.monotonic())))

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
            log.warning("curator job %s (%s %s) failed: %s", job["id"], job["kind"], job["target"], e)
            self.conn.execute(
                "UPDATE llm_jobs SET status = ?, attempts = ?, error = ?, updated_at = ? WHERE id = ?",
                (status, attempts, f"{type(e).__name__}: {e}"[:500], now(), job["id"]),
            )
            return True
        self.conn.execute("UPDATE llm_jobs SET status = 'done', error = NULL, updated_at = ? WHERE id = ?",
                          (now(), job["id"]))
        self.done_since_start += 1
        log.debug("curator %s %s in %.1fs", job["kind"], job["target"], time.monotonic() - started)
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

    def step(self, llm: LlmClient, at: datetime | None = None) -> float:
        """Do what is due now. Returns how long to sleep before the next step."""
        s = self.settings
        at = at or datetime.now()
        if not self.model_ready:
            wait = self.ensure_model(llm)
            if wait is not None:
                return wait
        if not guard.in_window(self.window, at):
            self.set_state("sleeping", f"outside {s.llm_window}")
            return min(guard.seconds_until_window(self.window, at), 600.0)
        reason = guard.busy_reason(s)
        if reason:
            self.set_state("hibernating", reason)
            return float(s.llm_hibernate_seconds)
        if time.monotonic() - self.last_plan > PLAN_EVERY or self.last_plan == 0:
            log.info("curator queued: %s", queue.plan(self.conn, s))
            self.last_plan = time.monotonic()
        batch = queue.pick(self.conn, s, s.llm_batch_size)
        if not batch:
            self.set_state("idle", "nothing to do")
            return float(IDLE_SLEEP)
        self.set_state("working")
        for i, job in enumerate(batch):
            if self.stop:
                break
            if i:  # the first job was just checked
                if not guard.in_window(self.window, datetime.now()):
                    break
                reason = guard.busy_reason(s)
                if reason:
                    self.set_state("hibernating", reason)
                    return float(s.llm_hibernate_seconds)
            if not self.run_job(llm, job):
                return float(IDLE_SLEEP)
        self.set_state("resting", "between batches")
        return float(s.llm_batch_pause)

    def run(self) -> None:
        s = self.settings
        n = queue.reset_running(self.conn)
        if n:
            log.info("curator resumed %d interrupted jobs", n)
        if not s.llm_url:
            log.warning("LLM_URL is not set: the curator has nothing to talk to and stays idle")
            while not self.stop:
                self.set_state("off", "LLM_URL is not set")
                self.sleep(3600)
            return
        log.info("curator started: model %s at %s, window %s, hibernates at %.0f%% CPU",
                 s.llm_model, s.llm_url, s.llm_window, s.llm_max_cpu)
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
        log.info("curator stopped")


def main() -> None:
    c = Curator()

    def _stop(*_):
        c.stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    c.run()
