"""Phase 4: stories."""

from __future__ import annotations

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from ..auth import CurrentUser, current_user, get_db
from ..config import get_settings
from ..db import kv_get, kv_set, now, transaction
from ..stories import builder
from ..stories.builder import build_stories, needs_rebuild, story_json
from ..music import catalog as music_catalog
from ..stories.render import queued_ahead, valid_music
from ..timeline import media_by_ids

router = APIRouter(tags=["stories"])


def _hidden_media(conn: sqlite3.Connection, user_id: int) -> set[int]:
    return {r[0] for r in conn.execute("SELECT media_id FROM story_hidden_media WHERE user_id = ?", (user_id,))}


def _own_story(conn: sqlite3.Connection, user_id: int, story_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM stories WHERE id = ? AND user_id = ?", (story_id, user_id)).fetchone()
    if row is None:
        raise HTTPException(404, "not found")
    return row


@router.get("/stories")
def list_stories(date: str | None = None, user: CurrentUser = Depends(current_user),
                 conn: sqlite3.Connection = Depends(get_db)):
    """Stories for a day (default today). Normally precomputed by the nightly job."""
    try:
        d = _parse(date)
    except ValueError:
        raise HTTPException(400, "date must be YYYY-MM-DD") from None
    key = f"stories_built:{user.id}:{d.isoformat()}"
    built = kv_get(conn, key)
    # Rebuild when never built, when new photos for this day's stories were indexed since,
    # or after 6 hours (AI scores and people arrive later and change the picks).
    if built is None or now() - int(built) > 6 * 3600 or needs_rebuild(conn, user.id, d, int(built)):
        build_stories(conn, user.id, d)
        kv_set(conn, key, str(now()))
    rows = conn.execute(
        "SELECT * FROM stories WHERE user_id = ? AND for_date = ? AND hidden = 0 ORDER BY score DESC",
        (user.id, d.isoformat()),
    ).fetchall()
    hidden = _hidden_media(conn, user.id)
    out = [story_json(conn, r, hidden) for r in rows]
    return {"date": d.isoformat(), "stories": [s for s in out if s["items"]]}


def _parse(value: str | None) -> date:
    return date.fromisoformat(value) if value else date.today()


@router.get("/stories/{story_id}")
def get_story(story_id: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    return story_json(conn, _own_story(conn, user.id, story_id), _hidden_media(conn, user.id))


class HideBody(BaseModel):
    media_id: int | None = None


@router.post("/stories/{story_id}/hide")
def hide(story_id: str, body: HideBody | None = None, user: CurrentUser = Depends(current_user),
         conn: sqlite3.Connection = Depends(get_db)):
    """Dismiss a whole story, or (with media_id) one photo from all future stories."""
    _own_story(conn, user.id, story_id)
    with transaction(conn):
        if body and body.media_id is not None:
            owned = conn.execute("SELECT 1 FROM media WHERE id = ? AND user_id = ?", (body.media_id, user.id)).fetchone()
            if not owned:
                raise HTTPException(404, "not found")
            conn.execute(
                "INSERT OR IGNORE INTO story_hidden_media (user_id, media_id) VALUES (?, ?)", (user.id, body.media_id)
            )
        else:
            conn.execute("UPDATE stories SET hidden = 1 WHERE id = ? AND user_id = ?", (story_id, user.id))
    return {"ok": True}


class RenderBody(BaseModel):
    music: str | None = None  # the song heard in the story (a catalog id); left out: the server picks
    redo: bool = False        # render a finished video again when the song changes or it was silent


def _wants_redo(settings, row: sqlite3.Row, music: str | None) -> bool:
    stored = row["music"]
    if music:
        return music != stored
    return not stored and music_catalog.has_tracks(settings.music_dir)  # silent, and songs exist now


@router.post("/stories/{story_id}/render", status_code=202)
def render(story_id: str, body: RenderBody | None = None, user: CurrentUser = Depends(current_user),
           conn: sqlite3.Connection = Depends(get_db)):
    """Ask for the story as a video, with the song the person heard (or one the server
    picks). A finished video is kept, unless redo asks for it with another song or it is silent."""
    _own_story(conn, user.id, story_id)
    body = body or RenderBody()
    settings = get_settings()
    music = valid_music(settings, body.music)  # an unknown or malformed id is ignored
    t = now()
    with transaction(conn):
        row = conn.execute("SELECT status, music FROM story_renders WHERE story_id = ?", (story_id,)).fetchone()
        if row is None:
            conn.execute(
                """INSERT INTO story_renders (story_id, user_id, status, music, requested_at, updated_at)
                   VALUES (?, ?, 'pending', ?, ?, ?)""",
                (story_id, user.id, music, t, t),
            )
        elif row["status"] in ("pending", "error") or (
                row["status"] == "done" and body.redo and _wants_redo(settings, row, music)):
            # music NULL: the server picks one at render time. The old video stays on disk
            # until the new one replaces it.
            new_music = music if music or row["status"] == "done" else row["music"]
            conn.execute(
                """UPDATE story_renders SET status = 'pending', music = ?, error = NULL,
                   requested_at = ?, updated_at = ? WHERE story_id = ?""",
                (new_music, t, t, story_id),
            )
    row = conn.execute("SELECT status, music FROM story_renders WHERE story_id = ?", (story_id,)).fetchone()
    return {"status": row["status"], "music": row["music"] or None, "video": f"/memories/v1/stories/{story_id}/video"}


@router.get("/stories/{story_id}/video")
def video(story_id: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    _own_story(conn, user.id, story_id)
    r = conn.execute("SELECT * FROM story_renders WHERE story_id = ? AND user_id = ?", (story_id, user.id)).fetchone()
    if r is None:
        raise HTTPException(404, "not rendered; POST /render first")
    if r["status"] == "error":
        raise HTTPException(409, r["error"] or "error")
    if r["status"] != "done" or not r["path"]:
        # Still waiting: "queued" is how many renders start before this one.
        return JSONResponse({"status": r["status"], "queued": queued_ahead(conn, story_id), "detail": r["status"]},
                            status_code=202)
    return FileResponse(r["path"], media_type="video/mp4", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/shuffle")
def shuffle(scope: str = Query("all", pattern="^(month|year|all)$"),
            month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$", description="YYYY-MM, default this month"),
            year: int | None = Query(None, ge=1800, le=2200, description="default this year"),
            limit: int = Query(30, ge=1, le=200),
            seed: str | None = Query(None, description="same seed, same mix; default a new mix each call"),
            user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """A random mix of good photos from a month, a year or all time, without near-identical
    shots (no screenshots, documents or blurry photos)."""
    import random
    import secrets

    seed = seed or secrets.token_hex(4)
    pool = builder.shuffle_pool(conn, user.id, scope, date.today(), month=month, year=year)
    picked = builder.shuffle(pool, random.Random(f"{user.id}:{scope}:{month}:{year}:{seed}"), limit)
    return {"scope": scope, "seed": seed, "total": len(pool),
            "items": media_by_ids(conn, user.id, [c.id for c in picked])}
