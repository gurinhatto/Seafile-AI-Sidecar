"""The admin page: /memories/admin (the page) and /memories/v1/admin/status (its data).

Only the Seafile accounts in ADMIN_EMAILS may read the data; with none set, the page is off.
The page signs in like the apps (POST /auth/login) and keeps the token in the browser tab only.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from contextlib import contextmanager
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

from .. import admin
from .. import admin_actions as acts
from .. import importer
from ..auth import CurrentUser, current_user, get_db
from ..config import get_settings
from ..seafile import SeafileClient
from . import requestlog

router = APIRouter(tags=["admin"])        # under /memories/v1
page_router = APIRouter(tags=["admin"])   # the page itself, under /memories/admin

PAGE_DIR = Path(__file__).parent / "admin"
PAGE_FILES = {"": ("index.html", "text/html; charset=utf-8"), "admin.js": ("admin.js", "text/javascript; charset=utf-8"),
              "admin.css": ("admin.css", "text/css; charset=utf-8"),
              # Installable app (PWA): manifest, service worker, icons.
              "manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
              "sw.js": ("sw.js", "text/javascript; charset=utf-8"),
              **{f: (f, "image/png") for f in ("favicon.png", "icon-192.png", "icon-512.png", "icon-maskable-512.png",
                                              "apple-touch-icon.png")}}
PAGE_HEADERS = {
    # Only this page's own files and calls; nothing inline, no framing, no referrer.
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self' data: blob:; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
SEAFILE_CHECK_EVERY = 30.0


def admin_user(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    allowed = get_settings().admin_emails
    if not allowed:
        raise HTTPException(404, "the admin page is off: set ADMIN_EMAILS in .env")
    if (user.email or "").lower() not in allowed:
        raise HTTPException(403, "this account is not an admin (ADMIN_EMAILS)")
    return user


class _SeafileCheck:
    """Whether Seafile answers, asked at most every 30 s (the page refreshes every few seconds)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = 0.0
        self._ok: bool | None = None

    def get(self) -> bool | None:
        with self._lock:
            if time.monotonic() - self._at < SEAFILE_CHECK_EVERY and self._ok is not None:
                return self._ok
        try:
            with SeafileClient() as sf:
                ok = sf.ping()
        except Exception:
            ok = False
        with self._lock:
            self._ok, self._at = ok, time.monotonic()
        return ok


seafile_check = _SeafileCheck()


@router.get("/admin/status")
def status(_admin: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    """Everything the admin page shows, in one answer."""
    return admin.report(conn, get_settings(), seafile_check.get(), requestlog.api_stats.snapshot())


# -- management ------------------------------------------------------------------------------


@contextmanager
def _answers():
    """The admin actions' errors as HTTP answers."""
    try:
        yield
    except acts.Denied as e:
        raise HTTPException(403, str(e)) from None
    except acts.NotFound as e:
        raise HTTPException(404, str(e)) from None
    except acts.Invalid as e:
        raise HTTPException(400, str(e)) from None
    except importer.Problem as e:
        raise HTTPException(400, str(e)) from None


def _allowed(user: CurrentUser) -> set[int] | None:
    return acts.content_users(get_settings(), user.id)


@router.get("/admin/me")
def me(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    """Who is signed in, whose photos they may see, and the users (for the page's filters)."""
    return {"id": user.id, "email": user.email, "content": "all" if get_settings().admin_content_all else "own",
            "users": [dict(r) for r in conn.execute("SELECT id, email FROM users ORDER BY id")]}


class Selection(BaseModel):
    action: str
    ids: list[int] = []
    priority: int | None = None


@router.get("/admin/jobs/worker")
def worker_jobs(status: str = "pending", stage: str | None = None, user_id: int | None = None,
                media_id: int | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    return acts.worker_jobs(conn, _allowed(user), status, stage, user_id, media_id, limit, offset)


@router.post("/admin/jobs/worker")
def worker_jobs_action(body: Selection, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"changed": acts.worker_job_action(conn, body.action, body.ids, user.id)}


@router.get("/admin/jobs/curator")
def curator_jobs(status: str = "pending", kind: str | None = None, user_id: int | None = None,
                 limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    from ..curator.service import paused

    return acts.curator_jobs(conn, get_settings(), _allowed(user), status, kind, user_id, limit, offset) | {
        "batch_detail": acts.curator_batch(conn), "paused": paused(conn)}


@router.post("/admin/jobs/curator")
def curator_jobs_action(body: Selection, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"changed": acts.curator_job_action(conn, body.action, body.ids, user.id, body.priority)}


class PauseBody(BaseModel):
    hours: float | None = None    # None: until resumed


@router.post("/admin/curator/pause")
def curator_pause(body: PauseBody, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"paused": acts.pause_curator(conn, user.id, body.hours)}


@router.post("/admin/curator/resume")
def curator_resume(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    acts.resume_curator(conn, user.id)
    return {"paused": None}


@router.post("/admin/curator/plan")
def curator_plan(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    acts.plan_now(conn, user.id)
    return {"ok": True}


class RenderSelection(BaseModel):
    action: str
    story_ids: list[str] = []


@router.get("/admin/renders")
def renders(status: str | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
            user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    return acts.renders(conn, _allowed(user), status, limit, offset)


@router.post("/admin/renders")
def renders_action(body: RenderSelection, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"changed": acts.render_action(conn, body.action, body.story_ids, user.id)}


@router.get("/admin/media")
def media(user_id: int | None = None, has: str | None = None, q: str | None = None,
          limit: int = Query(48, ge=1, le=200), offset: int = Query(0, ge=0),
          user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return acts.media_list(conn, _allowed(user), user_id, has, q, limit, offset)


@router.get("/admin/media/{media_id}")
def media_detail(media_id: int, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return acts.media_detail(conn, get_settings(), _allowed(user), media_id)


@router.get("/admin/media/{media_id}/thumb")
def media_thumb(media_id: int, size: int = 256, user: CurrentUser = Depends(admin_user),
                conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        path = acts.media_thumb(conn, get_settings(), _allowed(user), media_id, size)
    return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "private, max-age=3600"})


class Redo(BaseModel):
    stages: list[str] = []
    caption: bool = False


@router.post("/admin/media/{media_id}/redo")
def media_redo(media_id: int, body: Redo, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return acts.media_redo(conn, get_settings(), _allowed(user), media_id, body.stages, body.caption, user.id)


@router.get("/admin/stories")
def stories(start: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"), days: int = Query(3, ge=1, le=14),
            user_id: int | None = None, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    d = date.fromisoformat(start) if start else date.today()
    return acts.stories(conn, get_settings(), _allowed(user), d, days, user_id)


class StoryAction(BaseModel):
    action: str


@router.post("/admin/stories/{story_id}")
def story_action(story_id: str, body: StoryAction, user: CurrentUser = Depends(admin_user),
                 conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        acts.story_action(conn, get_settings(), _allowed(user), story_id, body.action, user.id)
    return {"ok": True}


class TaskBody(BaseModel):
    kind: str
    user_id: int | None = None
    days: int | None = None


@router.get("/admin/tasks")
def tasks(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    return {"tasks": acts.tasks(conn), "kinds": list(acts.TASK_KINDS)}


@router.post("/admin/tasks")
def add_task(body: TaskBody, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"id": acts.add_task(conn, body.kind, body.user_id, {"days": body.days or 2}, user.id)}


@router.get("/admin/settings")
def settings(user: CurrentUser = Depends(admin_user)):
    return {"settings": acts.settings_view(get_settings())}


# -- OneDrive import -------------------------------------------------------------------------------


@router.get("/admin/import")
def import_overview(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    active = importer.active_run(conn)
    return {"account": importer.account(conn), "staging": importer.staging_disk(get_settings()),
            "active": importer.run_detail(conn, active["id"]) if active else None, "runs": importer.runs(conn)}


class OneDriveLogin(BaseModel):
    text: str


@router.post("/admin/import/onedrive")
def import_connect(body: OneDriveLogin, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return importer.connect_onedrive(conn, body.text)


@router.delete("/admin/import/onedrive")
def import_disconnect(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        importer.disconnect_onedrive(conn)
    return {"ok": True}


@router.get("/admin/import/onedrive/folders")
def import_folders(path: str = "", user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"path": path.strip("/"), "folders": importer.folders(conn, path)}


@router.get("/admin/import/libraries")
def import_libraries(user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"libraries": importer.libraries(conn, user.id)}


class ImportBody(BaseModel):
    source: str = ""
    repo_id: str | None = None
    new_library: str | None = None
    target: str = "/"
    batch_gb: float = 100
    only_media: bool = False
    wait_index: bool = True
    bwlimit_mb: int = 0


@router.post("/admin/import/runs")
def import_start(body: ImportBody, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return {"id": importer.create_run(conn, user.id, body.source, body.repo_id, body.new_library, body.target,
                                          body.batch_gb, body.only_media, body.wait_index, body.bwlimit_mb)}


@router.get("/admin/import/runs/{run_id}")
def import_run(run_id: int, user: CurrentUser = Depends(admin_user), conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        return importer.run_detail(conn, run_id)


class ImportAction(BaseModel):
    action: str


@router.post("/admin/import/runs/{run_id}")
def import_action(run_id: int, body: ImportAction, user: CurrentUser = Depends(admin_user),
                  conn: sqlite3.Connection = Depends(get_db)):
    with _answers():
        importer.run_action(conn, run_id, body.action, user.id)
    return {"ok": True}


# -- the page ------------------------------------------------------------------------------------


@page_router.get("/memories/admin", include_in_schema=False)
def page_root():
    return RedirectResponse("/memories/admin/", status_code=308)


@page_router.get("/memories/admin/{name}", include_in_schema=False)
@page_router.get("/memories/admin/", include_in_schema=False)
def page(name: str = ""):
    if name not in PAGE_FILES:
        raise HTTPException(404, "not found")
    file, media_type = PAGE_FILES[name]
    return FileResponse(PAGE_DIR / file, media_type=media_type, headers=PAGE_HEADERS)
