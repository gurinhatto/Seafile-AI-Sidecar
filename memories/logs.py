"""Readable logs: one format for every service, plain sentences, no library chatter.

    2026-12-15 02:10:03 api     GET /stories -> 200 in 34 ms (user 3)
    2026-12-15 02:10:41 worker  last minute: 18 photos indexed, 20 tagged ... | waiting: 1,240 to index
    2026-12-15 02:16:25 curator caption for photo 1234 done in 5 min 42 s | 180 captions left

LOG_LEVEL=DEBUG shows more; WARNING shows only problems.
"""

from __future__ import annotations

import logging
import os

# Libraries that log every HTTP call or migration step at INFO. Their problems still show.
QUIET = ("httpx", "httpcore", "alembic", "PIL", "urllib3", "multipart", "uvicorn.access")


class _Service(logging.Filter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def filter(self, record: logging.LogRecord) -> bool:
        record.service = self.service
        return True


def setup(service: str) -> None:
    """Configure the root logger for one service (api, worker, curator, or a command)."""
    handler = logging.StreamHandler()
    handler.addFilter(_Service(service))
    handler.setFormatter(logging.Formatter("%(asctime)s %(service)-7s %(levelname_short)s%(message)s",
                                           datefmt="%Y-%m-%d %H:%M:%S"))
    handler.addFilter(_level_prefix)
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


def _level_prefix(record: logging.LogRecord) -> bool:
    """INFO lines carry no level word; problems say so up front."""
    record.levelname_short = "" if record.levelno == logging.INFO else f"{record.levelname}: "
    return True


def n(x: int) -> str:
    """1240 -> '1,240'."""
    return f"{x:,}"


def duration(seconds: float) -> str:
    """342.4 -> '5 min 42 s', 3.2 -> '3.2 s', 0.034 -> '34 ms'."""
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    m, s = divmod(round(seconds), 60)
    if m < 60:
        return f"{m} min {s} s"
    h, m = divmod(m, 60)
    return f"{h} h {m} min"


def plural(count: int, word: str, many: str | None = None) -> str:
    return f"{n(count)} {word if count == 1 else (many or word + 's')}"
