"""Story music for the apps: the catalog and the clips (filled weekly by the worker)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, JSONResponse

from ..auth import CurrentUser, current_user
from ..config import get_settings
from ..music import catalog as cat

router = APIRouter(tags=["music"])


@router.get("/music/catalog")
def catalog(user: CurrentUser = Depends(current_user)):
    """catalog.json as the worker wrote it; {"tracks": []} before the first run."""
    return JSONResponse(cat.load(get_settings().music_dir), headers={"Cache-Control": "no-cache"})


@router.get("/music/{track_id}.mp3")
def track(track_id: str, user: CurrentUser = Depends(current_user)):
    """One clip. Ids are checked against ^[a-z0-9]+-[0-9a-f]{8}$ before the disk is touched."""
    path = cat.track_file(get_settings().music_dir, track_id)
    if path is None:
        raise HTTPException(404, "not found")
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=86400"})
