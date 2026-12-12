"""Phase 2: timeline, On this day, years, months, days, places, media, thumbnails."""

from __future__ import annotations

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse, Response

from .. import timeline as tl
from ..auth import CurrentUser, current_user, get_db
from ..config import get_settings
from ..indexer.thumbs import thumb_path
from ..seafile import SeafileAuthError, SeafileClient, SeafileError, SeafileUnavailable

router = APIRouter(tags=["photos"])
THUMB_CACHE = "private, max-age=31536000, immutable"


def _date(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "date must be YYYY-MM-DD") from None


@router.get("/timeline")
def get_timeline(
    cursor: str | None = None,
    limit: int = Query(200, ge=1, le=500),
    user: CurrentUser = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    try:
        return tl.timeline(conn, user.id, cursor, limit)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "bad cursor") from None


@router.get("/on-this-day")
def get_on_this_day(date: str | None = None, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    return tl.on_this_day(conn, user.id, _date(date))


@router.get("/years")
def get_years(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    return {"years": tl.years(conn, user.id)}


@router.get("/months")
def get_months(year: int = Query(..., ge=1900, le=2200), user: CurrentUser = Depends(current_user),
               conn: sqlite3.Connection = Depends(get_db)):
    return {"year": year, "months": tl.months(conn, user.id, year)}


@router.get("/days")
def get_days(month: str = Query(..., pattern=r"^\d{4}-\d{2}$"), user: CurrentUser = Depends(current_user),
             conn: sqlite3.Connection = Depends(get_db)):
    return {"month": month, "days": tl.days(conn, user.id, month)}


@router.get("/places")
def get_places(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Places for the Map view: name, lat, lon, count, cover (a media object)."""
    return {"places": tl.places(conn, user.id)}


@router.get("/albums")
def get_albums(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Automatic albums grouped as People, Places, Things (tags) and Years."""
    return {"albums": tl.albums(conn, user.id)}


@router.get("/albums/{album_id:path}/items")
def get_album_items(album_id: str, cursor: str | None = None, limit: int = Query(1000, ge=1, le=5000),
                    user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    try:
        out = tl.album_items(conn, user.id, album_id, cursor, limit)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "bad cursor") from None
    if out is None:
        raise HTTPException(404, "unknown album; ids look like person:N, place:X, tag:x or year:N")
    return out


def _own(conn: sqlite3.Connection, user: CurrentUser, media_id: int) -> sqlite3.Row:
    row = tl.get_media(conn, user.id, media_id)
    if row is None:  # also for other users' media: never confirm it exists
        raise HTTPException(404, "not found")
    return row


@router.get("/media/{media_id}")
def get_media(media_id: int, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    row = _own(conn, user, media_id)
    out = tl.media_list(conn, [row])[0]
    out["status"] = row["status"]
    out["tag_scores"] = [dict(r) for r in conn.execute("SELECT label, score FROM tags WHERE media_id = ? ORDER BY score DESC", (media_id,))]
    text = conn.execute("SELECT text FROM media_text WHERE media_id = ?", (media_id,)).fetchone()
    out["text"] = text["text"] if text and text["text"] else None  # OCR, when the model is installed
    cap = conn.execute("SELECT caption FROM media_caption WHERE media_id = ?", (media_id,)).fetchone()
    out["caption"] = cap["caption"] if cap and cap["caption"] else None  # from the curator, when it runs
    out["faces"] = [
        {"id": r["id"], "person_id": r["person_id"], "box": [r["x"], r["y"], r["w"], r["h"]]}
        for r in conn.execute("SELECT * FROM faces WHERE media_id = ? AND removed = 0", (media_id,))
    ]
    return out


@router.get("/media/{media_id}/thumb")
def get_thumb(media_id: int, size: int = Query(256), user: CurrentUser = Depends(current_user),
              conn: sqlite3.Connection = Depends(get_db)):
    if size not in (256, 1024):
        raise HTTPException(400, "size must be 256 or 1024")
    row = _own(conn, user, media_id)
    if not row["thumb_key"]:
        raise HTTPException(404, "thumbnail not ready yet")
    s = get_settings()
    path = thumb_path(s.thumbs_dir, row["thumb_key"], size)
    if not path.exists():
        raise HTTPException(404, "thumbnail not ready yet")
    if s.thumb_accel:
        # The reverse proxy serves the file from disk (see deploy/Caddyfile).
        rel = path.relative_to(s.cache_dir).as_posix()
        return Response(headers={"X-Accel-Redirect": f"/{rel}", "Cache-Control": THUMB_CACHE})
    return FileResponse(path, media_type="image/webp", headers={"Cache-Control": THUMB_CACHE})


@router.get("/media/{media_id}/original")
def get_original(media_id: int, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Redirect to Seafile's download link: the original never passes through this service."""
    row = _own(conn, user, media_id)
    try:
        with SeafileClient(user.token) as sf:
            link = sf.file_download_link(row["repo_id"], row["path"], reuse=False)
    except SeafileAuthError:
        raise HTTPException(401, "Seafile rejected the token; sign in again") from None
    except SeafileUnavailable:
        raise HTTPException(503, "Seafile is unreachable") from None
    except SeafileError:
        raise HTTPException(404, "file not found in Seafile") from None
    return RedirectResponse(link, status_code=302)
