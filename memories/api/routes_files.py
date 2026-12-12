"""Files area of the app (Phase 3 step 6) and AI picks (Phase 3 step 5)."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import files as files_mod
from .. import suggestions as sugg
from ..auth import CurrentUser, current_user, get_db

router = APIRouter(tags=["files"])


@router.get("/files/recent")
def recent(limit: int = Query(50, ge=1, le=500), user: CurrentUser = Depends(current_user),
           conn: sqlite3.Connection = Depends(get_db)):
    """Recently changed files (never from encrypted libraries)."""
    return {"items": files_mod.recent(conn, user.id, limit)}


@router.get("/files/counts")
def counts(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    return files_mod.counts(conn, user.id)


@router.get("/files/search")
def search(q: str = Query(..., min_length=1, max_length=200), limit: int = Query(100, ge=1, le=500),
           user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Files whose name or folder path contains every word of q, then documents containing them."""
    return {"query": q, "items": files_mod.search(conn, user.id, q, limit)}


@router.get("/files")
def by_type(type: str = Query(..., pattern="^(video|document|other)$"),
            sub: str | None = Query(None, pattern="^(all|video|pdf|word|excel|powerpoint|text|image|audio|archive|other)$"),
            cursor: str | None = None, limit: int = Query(100, ge=1, le=500),
            user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Files of one type, newest first, paged by cursor."""
    try:
        return files_mod.by_type(conn, user.id, type, None if sub in (None, "all") else sub, cursor, limit)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "bad cursor") from None


@router.get("/suggestions")
def suggestions(view: str, favourites: str | None = Query(None, description="comma-separated media ids"),
                refresh: bool = False, user: CurrentUser = Depends(current_user),
                conn: sqlite3.Connection = Depends(get_db)):
    """AI picks for one app view. An empty list means: hide the row."""
    if view not in sugg.VIEWS:
        raise HTTPException(400, f"view must be one of: {', '.join(sugg.VIEWS)}")
    favs = []
    if favourites:
        try:
            favs = [int(x) for x in favourites.split(",") if x.strip()][:500]
        except ValueError:
            raise HTTPException(400, "favourites must be comma-separated ids") from None
    return {"view": view, "suggestions": sugg.get(conn, user.id, view, favs, refresh)}
