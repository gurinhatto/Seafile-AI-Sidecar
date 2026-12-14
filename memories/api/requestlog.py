"""One log line per call from the apps: what was asked, the answer, how long, for whom.

    GET /stories -> 200 in 34 ms (user 3)
    POST /people/12/move -> 200 in 120 ms (user 3)
    GET /search -> 200 in 1.4 s (user 3) SLOW
    app loaded 230 pictures (thumbnails, faces, videos, music) in the last minute (user 3)

Never logged: query strings (search words, file names), tokens, bodies. Thumbnails, face
pictures, story videos and music clips come in hundreds while scrolling, so they are
counted and summed up once a minute. Health checks (Docker, every 30 s) are not logged.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter

from ..logs import duration, plural

log = logging.getLogger("memories.api.requests")

PREFIX = "/memories/v1"
BULK = re.compile(r"/thumb$|/video$|\.mp3$")
SKIP = re.compile(r"^(/memories/v1)?/health(/live)?$")
SLOW_SECONDS = 1.0
SUMMARY_EVERY = 60.0


class RequestLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bulk: Counter[int | None] = Counter()
        self._bulk_errors = 0
        self._since = time.monotonic()

    def record(self, method: str, path: str, status: int, seconds: float, user_id: int | None) -> None:
        if SKIP.match(path):
            return
        short = path[len(PREFIX):] if path.startswith(PREFIX) else path
        if BULK.search(path) and status < 400:
            with self._lock:
                self._bulk[user_id] += 1
            self.flush()
            return
        who = f" (user {user_id})" if user_id is not None else ""
        slow = " SLOW" if seconds >= SLOW_SECONDS else ""
        line = f"{method} {short or '/'} -> {status} in {duration(seconds)}{who}{slow}"
        if status >= 500:
            log.error(line)
        elif status in (401, 403) or (status >= 400 and status != 404):
            log.warning(line)
        else:
            log.info(line)
        self.flush()

    def flush(self, force: bool = False) -> None:
        with self._lock:
            if not self._bulk or (not force and time.monotonic() - self._since < SUMMARY_EVERY):
                return
            counts, self._bulk = self._bulk, Counter()
            self._since = time.monotonic()
        for user_id, count in counts.items():
            who = f" (user {user_id})" if user_id is not None else ""
            log.info(f"app loaded {plural(count, 'picture')} (thumbnails, faces, videos, music) "
                     f"in the last minute{who}")


requests_log = RequestLog()


def install(app) -> None:
    @app.middleware("http")
    async def _log_requests(request, call_next):
        started = time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            user_id = getattr(request.state, "user_id", None)
            requests_log.record(request.method, request.url.path, status, time.monotonic() - started, user_id)
