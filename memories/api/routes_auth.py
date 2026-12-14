"""Login, logout, crawl requests, status and health."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import crypto
from ..auth import CurrentUser, current_user, forget_token, get_db, login_limiter, token_cache, upsert_user
from ..config import get_settings
from ..db import kv_get, now
from ..ops import health as health_report
from ..seafile import InvalidCredentials, OTPRequired, SeafileClient, SeafileError, SeafileUnavailable

router = APIRouter(tags=["auth"])
health_router = APIRouter(tags=["health"])


class LoginBody(BaseModel):
    server: str | None = None
    username: str
    password: str
    otp: str | None = None


def _same_server(a: str, b: str) -> bool:
    norm = lambda u: u.lower().rstrip("/").removesuffix("/seafile")  # noqa: E731
    return norm(a) == norm(b)


@router.post("/auth/login")
def login(body: LoginBody, request: Request, conn: sqlite3.Connection = Depends(get_db)):
    """Same login as the Seafile app: credentials go to Seafile, the Seafile token comes back."""
    login_limiter.check(request.client.host if request.client else "unknown")
    s = get_settings()
    if body.server and not (_same_server(body.server, s.seafile_url) or _same_server(body.server, s.seafile_internal_url)):
        raise HTTPException(400, f"this service works with {s.seafile_url} only")
    try:
        with SeafileClient() as sf:
            token = sf.auth_token(body.username, body.password, body.otp)
        with SeafileClient(token) as sf:
            info = sf.account_info()
    except OTPRequired:
        return JSONResponse({"detail": "otp_required"}, status_code=401, headers={"X-Seafile-OTP": "required"})
    except InvalidCredentials:
        raise HTTPException(401, "invalid username, password or code") from None
    except SeafileUnavailable:
        raise HTTPException(503, "Seafile is unreachable") from None
    except SeafileError:
        raise HTTPException(502, "unexpected answer from Seafile") from None
    user_id = upsert_user(conn, info["email"], info.get("name"), token)
    token_cache.put(crypto.token_fingerprint(token), user_id, info["email"])
    return {"token": token, "email": info["email"], "name": info.get("name")}


@router.post("/auth/logout")
def logout(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Forget the stored token. The app deletes its own copy."""
    forget_token(conn, user.id, needs_login=False)
    return {"ok": True}


@router.get("/auth/me")
def me(user: CurrentUser = Depends(current_user)):
    return {"id": user.id, "email": user.email}


@router.post("/crawl")
def request_crawl(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    conn.execute(
        "INSERT INTO crawl_requests (user_id, requested_at) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET requested_at = excluded.requested_at",
        (user.id, now()),
    )
    return {"queued": True}


@router.get("/status")
def status(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Indexing progress for the signed-in user."""
    media = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM media WHERE user_id = ? GROUP BY status", (user.id,))}
    jobs = {f"{r['stage']}_{r['status']}": r["n"] for r in conn.execute(
        """SELECT j.stage, j.status, COUNT(*) AS n FROM jobs j JOIN media m ON m.id = j.media_id
           WHERE m.user_id = ? GROUP BY j.stage, j.status""", (user.id,))}
    u = conn.execute("SELECT needs_login FROM users WHERE id = ?", (user.id,)).fetchone()
    libs = conn.execute(
        "SELECT repo_id, name, encrypted, last_crawl FROM repos WHERE user_id = ? ORDER BY name", (user.id,)
    ).fetchall()
    return {
        "media": media,
        "jobs": jobs,
        "needs_login": bool(u["needs_login"]) if u else False,
        "libraries": [dict(r) | {"encrypted": bool(r["encrypted"])} for r in libs],
        "crawl_pending": conn.execute("SELECT 1 FROM crawl_requests WHERE user_id = ?", (user.id,)).fetchone() is not None,
        "curator": _curator(conn, user.id),
        "music": _music(),
    }


def _music() -> dict:
    """Story music: how many clips the weekly fetch has collected, and when it last ran."""
    from ..config import get_settings
    from ..music.catalog import summary

    return summary(get_settings().music_dir)


def _curator(conn: sqlite3.Connection, user_id: int) -> dict:
    """The language-model curator: its state (working, resting, hibernating, sleeping, off) and this user's queue."""
    import json

    from ..curator.queue import stats

    raw = kv_get(conn, "curator_state")
    state = json.loads(raw) if raw else {"state": "not running"}
    return state | {"queue": stats(conn, user_id)}


@health_router.get("/health/live")
def live():
    """Liveness for the container healthcheck: the process answers and the database opens."""
    return {"ok": True}


@health_router.get("/health")
def health(conn: sqlite3.Connection = Depends(get_db)):
    with SeafileClient() as sf:
        ok = sf.ping()
    report = health_report(conn, get_settings(), ok)
    return JSONResponse(report, status_code=200 if report["status"] == "ok" else 503)
