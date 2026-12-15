"""The music folder: catalog.json and one <id>.mp3 per track.

Written by memories.music.fetch, served by the API as is. A track is never changed or
renamed once listed: phones keep their own copy and tell tracks apart by id.
"""

from __future__ import annotations

import json
import os
import random
import re
from pathlib import Path
from typing import Any

TRACK_ID = re.compile(r"^[a-z0-9]+-[0-9a-f]{8}$")


def catalog_path(music_dir: Path) -> Path:
    return music_dir / "catalog.json"


def load(music_dir: Path) -> dict[str, Any]:
    """The catalog, or an empty one when there is none yet (or it cannot be read)."""
    try:
        with open(catalog_path(music_dir)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"tracks": []}
    if not isinstance(data, dict) or not isinstance(data.get("tracks"), list):
        return {"tracks": []}
    return data


def save(music_dir: Path, catalog: dict[str, Any]) -> None:
    """Write atomically: a reader never sees half a file."""
    path = catalog_path(music_dir)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(catalog, f, indent=1)
    os.replace(tmp, path)


def track_file(music_dir: Path, track_id: str) -> Path | None:
    """The clip for a valid id, or None (bad id or no file). Ids are checked before the disk."""
    if not TRACK_ID.match(track_id):
        return None
    p = music_dir / f"{track_id}.mp3"
    return p if p.is_file() else None


def rejected(music_dir: Path) -> set[str]:
    """archive.org items never to pick again (reviewed and found unfit)."""
    try:
        with open(music_dir / "rejected.json") as f:
            return set(json.load(f))
    except (OSError, ValueError, TypeError):
        return set()


def summary(music_dir: Path) -> dict[str, Any]:
    c = load(music_dir)
    return {"tracks": len(c["tracks"]), "updated": c.get("updated")}


def pick(music_dir: Path, style: str, rng: random.Random | None = None) -> str | None:
    """A random track of this style that is on disk; any style when it has none; None when
    the folder has no music at all."""
    rng = rng or random.Random()
    tracks = [t for t in load(music_dir)["tracks"] if isinstance(t, dict) and isinstance(t.get("id"), str)
              and track_file(music_dir, t["id"])]
    mine = [t for t in tracks if t.get("style") == style]
    pool = mine or tracks
    return rng.choice(pool)["id"] if pool else None


def has_tracks(music_dir: Path) -> bool:
    return pick(music_dir, "") is not None
