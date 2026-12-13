"""Clean up (photos to maybe remove) and Best of (a year's best photos)."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import cleanup
from ..auth import CurrentUser, current_user, get_db

router = APIRouter(tags=["cleanup"])


def _favourites(value: str | None) -> set[int]:
    try:
        return {int(x) for x in (value or "").split(",") if x.strip()}
    except ValueError:
        raise HTTPException(400, "favourites must be comma-separated media ids") from None


@router.get("/cleanup")
def overview(favourites: str | None = Query(None, description="comma-separated media ids, never shown"),
             user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Groups the person may want to clean up: duplicates, blurry, low_quality, screenshots.
    Groups with nothing in them are left out. Nothing is deleted by the server."""
    return {"groups": cleanup.overview(conn, user.id, _favourites(favourites))}


@router.get("/cleanup/{group}")
def group(group: str, cursor: str | None = None, limit: int = Query(200, ge=1, le=500),
          favourites: str | None = Query(None, description="comma-separated media ids, never shown"),
          user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """One group's photos, best candidates first (blurriest, lowest score, newest screenshots)."""
    if group not in cleanup.GROUPS:
        raise HTTPException(404, "unknown group; one of " + ", ".join(cleanup.GROUPS))
    try:
        return cleanup.group_page(conn, user.id, group, cursor, limit, _favourites(favourites))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "bad cursor") from None


@router.get("/best")
def best(year: int | None = Query(None, ge=1800, le=2200), limit: int = Query(120, ge=1, le=500),
         user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """The best photos of a year (default: the latest year with photos), and every year that has photos."""
    return cleanup.best(conn, user.id, year, limit)
