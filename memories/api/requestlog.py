"""One log line per call from the apps: what was asked, the answer, how long, for whom.

    GET /stories -> 200 in 34 ms (user 3)
    POST /people/12/move -> 200 in 120 ms (user 3)
    GET /search -> 200 in 1.4 s (user 3) SLOW
    app loaded 230 pictures (thumbnails, faces, videos, music) in the last minute (user 3)

Never logged: query strings (search words, file names), tokens, bodies. Thumbnails, face
pictures, story videos and music clips come in hundreds while scrolling, so they are
counted and summed up once a minute. Health checks (Docker, every 30 s) and the admin
page's own refreshes are not logged.

The same calls feed ApiStats, which the admin page reads: counts per minute for the last
hour, per route and recent problems. Routes are kept as their template
(/albums/{album_id}/items), never the path asked for, so no place, tag or file name is kept.
Each API process counts its own calls (API_WORKERS > 1 shows one process's share).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter, deque
from typing import Any

from ..logs import duration, plural

log = logging.getLogger("memories.api.requests")

PREFIX = "/memories/v1"
BULK = re.compile(r"/thumb$|/video$|\.mp3$")
SKIP = re.compile(r"^(/memories/v1)?/health(/live)?$|^/memories/admin(/|$)|^/memories/v1/admin/")
SLOW_SECONDS = 1.0
CONVERTER = re.compile(r"\{(\w+):\w+\}")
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


class ApiStats:
    """What the API did lately, for the admin page. All in memory: a restart starts over."""

    MINUTES = 60   # per-minute buckets kept
    PROBLEMS = 30  # recent errors and slow calls kept

    def __init__(self, clock=time.time) -> None:
        self._lock = threading.Lock()
        self.clock = clock
        self.started = clock()
        self.in_flight = 0
        self._minutes: deque[dict[str, Any]] = deque(maxlen=self.MINUTES)
        self._routes: dict[str, dict[str, float]] = {}
        self._problems: deque[dict[str, Any]] = deque(maxlen=self.PROBLEMS)

    def _bucket(self, t: float) -> dict[str, Any]:
        minute = int(t // 60) * 60
        if not self._minutes or self._minutes[-1]["at"] != minute:
            self._minutes.append({"at": minute, "calls": 0, "pictures": 0, "errors": 0, "rejected": 0,
                                  "slow": 0, "seconds": 0.0})
        return self._minutes[-1]

    def record(self, method: str, route: str, status: int, seconds: float, user_id: int | None,
               bulk: bool) -> None:
        t = self.clock()
        with self._lock:
            b = self._bucket(t)
            b["pictures" if bulk else "calls"] += 1
            b["seconds"] += seconds
            if status >= 500:
                b["errors"] += 1
            elif status in (401, 403, 429):
                b["rejected"] += 1
            slow = seconds >= SLOW_SECONDS and not bulk
            if slow:
                b["slow"] += 1
            key = f"{method} {route}"
            r = self._routes.setdefault(key, {"calls": 0, "errors": 0, "seconds": 0.0, "max_seconds": 0.0})
            r["calls"] += 1
            r["seconds"] += seconds
            r["max_seconds"] = max(r["max_seconds"], seconds)
            if status >= 500:
                r["errors"] += 1
            if status >= 500 or slow or (status >= 400 and status not in (404, 409) and not bulk):
                self._problems.append({"at": int(t), "method": method, "route": route, "status": status,
                                       "ms": round(seconds * 1000), "user": user_id})

    def snapshot(self, top: int = 15) -> dict[str, Any]:
        t = self.clock()
        with self._lock:
            minutes = [dict(m) | {"seconds": round(m["seconds"], 3)} for m in self._minutes
                       if m["at"] > t - self.MINUTES * 60]
            routes = sorted(self._routes.items(), key=lambda kv: -kv[1]["calls"])[:top]
            problems = list(self._problems)[::-1]
            in_flight = self.in_flight
        last_hour = {k: sum(m[k] for m in minutes) for k in ("calls", "pictures", "errors", "rejected", "slow")}
        return {
            "up_seconds": int(t - self.started),
            "in_flight": in_flight,
            "last_hour": last_hour,
            "minutes": minutes,
            "routes": [{"route": k, "calls": int(v["calls"]), "errors": int(v["errors"]),
                        "avg_ms": round(1000 * v["seconds"] / v["calls"]), "max_ms": round(1000 * v["max_seconds"])}
                       for k, v in routes],
            "problems": problems,
        }


requests_log = RequestLog()
api_stats = ApiStats()


def route_of(request) -> str:
    """The route's template, e.g. /people/{person_id}/move; 'unknown route' for a path that
    matched none (never the path itself: it could carry a name)."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if not path:
        return "unknown route"
    path = CONVERTER.sub(r"{\1}", path)  # {album_id:path} -> {album_id}
    return path[len(PREFIX):] if path.startswith(PREFIX) else path


def install(app) -> None:
    @app.middleware("http")
    async def _log_requests(request, call_next):
        started = time.monotonic()
        status = 500
        path = request.url.path
        counted = not SKIP.match(path)
        if counted:
            api_stats.in_flight += 1
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            seconds = time.monotonic() - started
            user_id = getattr(request.state, "user_id", None)
            requests_log.record(request.method, path, status, seconds, user_id)
            if counted:
                api_stats.in_flight -= 1
                api_stats.record(request.method, route_of(request), status, seconds, user_id,
                                 bulk=bool(BULK.search(path)) and status < 400)
