"""Seafile-token authentication.

The service has no accounts. A request carries `Authorization: Token <seafile token>`.
The token is checked against Seafile `GET /api2/account/info/`, cached for a few
minutes, and the account email becomes the user identity. The token is stored
encrypted so the worker can index that user's libraries in the background.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, Response

from . import crypto
from .config import get_settings
from .db import connect, now
from .seafile import SeafileAuthError, SeafileClient, SeafileError, SeafileUnavailable

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CurrentUser:
    id: int
    email: str
    token: str
    seafile_unreachable: bool = False


class _TokenCache:
    def __init__(self) -> None:
        self._data: dict[str, tuple[int, str, float]] = {}
        self._lock = threading.Lock()

    def get(self, fp: str) -> tuple[int, str] | None:
        with self._lock:
            hit = self._data.get(fp)
            if hit and hit[2] > time.monotonic():
                return hit[0], hit[1]
            self._data.pop(fp, None)
            return None

    def put(self, fp: str, user_id: int, email: str) -> None:
        with self._lock:
            self._data[fp] = (user_id, email, time.monotonic() + get_settings().token_cache_seconds)

    def drop(self, fp: str) -> None:
        with self._lock:
            self._data.pop(fp, None)

    def drop_user(self, user_id: int) -> None:
        with self._lock:
            for k in [k for k, v in self._data.items() if v[0] == user_id]:
                del self._data[k]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


token_cache = _TokenCache()


def parse_token(header: str | None) -> str:
    if not header:
        raise HTTPException(401, "missing Authorization header", headers={"WWW-Authenticate": "Token"})
    scheme, _, value = header.strip().partition(" ")
    if scheme.lower() not in ("token", "bearer") or not value.strip():
        raise HTTPException(401, "expected 'Authorization: Token <seafile token>'", headers={"WWW-Authenticate": "Token"})
    return value.strip()


def upsert_user(conn: sqlite3.Connection, email: str, name: str | None, token: str) -> int:
    """Record the user and keep their latest token (encrypted) for background work."""
    fp = crypto.token_fingerprint(token)
    enc = crypto.encrypt_token(token)
    t = now()
    conn.execute(
        """
        INSERT INTO users (email, name, token_enc, token_hash, needs_login, created_at, last_seen)
        VALUES (:email, :name, :enc, :fp, 0, :t, :t)
        ON CONFLICT(email) DO UPDATE SET
          name = COALESCE(excluded.name, users.name),
          token_enc = excluded.token_enc,
          token_hash = excluded.token_hash,
          needs_login = 0,
          last_seen = excluded.last_seen
        """,
        {"email": email, "name": name, "enc": enc, "fp": fp, "t": t},
    )
    return conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]


def forget_token(conn: sqlite3.Connection, user_id: int, needs_login: bool) -> None:
    conn.execute(
        "UPDATE users SET token_enc = NULL, token_hash = NULL, needs_login = ? WHERE id = ?",
        (1 if needs_login else 0, user_id),
    )
    token_cache.drop_user(user_id)


def validate_token(conn: sqlite3.Connection, token: str) -> CurrentUser:
    fp = crypto.token_fingerprint(token)
    hit = token_cache.get(fp)
    if hit:
        return CurrentUser(hit[0], hit[1], token)
    try:
        with SeafileClient(token) as sf:
            info = sf.account_info()
    except SeafileAuthError:
        row = conn.execute("SELECT id FROM users WHERE token_hash = ?", (fp,)).fetchone()
        if row:
            forget_token(conn, row["id"], needs_login=True)
        raise HTTPException(401, "Seafile rejected the token; sign in again") from None
    except SeafileUnavailable:
        # Seafile is down: answer from our own data for tokens we have seen.
        row = conn.execute("SELECT id, email FROM users WHERE token_hash = ?", (fp,)).fetchone()
        if row:
            return CurrentUser(row["id"], row["email"], token, seafile_unreachable=True)
        raise HTTPException(503, "Seafile is unreachable") from None
    except SeafileError:
        raise HTTPException(502, "unexpected answer from Seafile") from None
    email = info.get("email")
    if not email:
        raise HTTPException(502, "Seafile account info has no email")
    user_id = upsert_user(conn, email, info.get("name"), token)
    token_cache.put(fp, user_id, email)
    return CurrentUser(user_id, email, token)


# -- FastAPI dependencies ------------------------------------------------------


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def current_user(request: Request, response: Response, conn: sqlite3.Connection = Depends(get_db)) -> CurrentUser:
    user = validate_token(conn, parse_token(request.headers.get("Authorization")))
    request.state.user_id = user.id  # for the request log line
    if user.seafile_unreachable:
        response.headers["X-Seafile-Unreachable"] = "1"
    return user


# -- login rate limit ------------------------------------------------------------


class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        limit = get_settings().login_rate_per_minute
        t = time.monotonic()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] < t - 60:
                q.popleft()
            if len(q) >= limit:
                raise HTTPException(429, "too many login attempts, wait a minute", headers={"Retry-After": "60"})
            q.append(t)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = RateLimiter()
