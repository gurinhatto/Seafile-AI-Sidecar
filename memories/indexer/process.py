"""Index one media item: download, metadata, date, place, hash, thumbnails.

One file at a time. The original is downloaded to a temp folder and deleted
right after; only thumbnails are kept.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import tempfile
from pathlib import Path

from ..config import Settings
from ..db import now, transaction
from ..seafile import SeafileAuthError, SeafileClient, SeafileUnavailable
from . import metadata, thumbs
from .geo import Geocoder

log = logging.getLogger(__name__)

AI_STAGES = ("embed", "faces", "aesthetic", "ocr")
BACKFILL_AGE_SECONDS = 30 * 86400


def file_hash(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def index_one(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    client: SeafileClient,
    settings: Settings,
    geocoder: Geocoder,
) -> str:
    """Index a 'new' media row. Returns the resulting status.

    SeafileAuthError and SeafileUnavailable propagate so the worker can pause
    the user or back off; any other failure is recorded on the row.
    """
    try:
        return _index(conn, row, client, settings, geocoder)
    except (SeafileAuthError, SeafileUnavailable):
        raise
    except Exception as e:
        attempts = row["attempts"] + 1
        status = "error" if attempts >= settings.max_job_attempts else "new"
        log.warning("indexing media %s failed (attempt %d): %s", row["id"], attempts, e)
        conn.execute(
            "UPDATE media SET attempts = ?, status = ?, error = ? WHERE id = ?",
            (attempts, status, f"{type(e).__name__}: {e}"[:500], row["id"]),
        )
        return status


def _index(conn: sqlite3.Connection, row: sqlite3.Row, client: SeafileClient, settings: Settings, geocoder: Geocoder) -> str:
    link = client.file_download_link(row["repo_id"], row["path"])
    suffix = Path(row["path"]).suffix.lower()
    with tempfile.TemporaryDirectory(prefix="memories-") as td:
        local = Path(td) / f"original{suffix}"
        client.download(link, local)
        content_hash = file_hash(local)

        # A file that was moved or renamed: reuse the old row, keep its people and tags.
        moved = conn.execute(
            """SELECT id FROM media WHERE user_id = ? AND content_hash = ? AND status = 'missing' AND id != ?
               ORDER BY missing_since DESC LIMIT 1""",
            (row["user_id"], content_hash, row["id"]),
        ).fetchone()
        if moved:
            with transaction(conn):
                conn.execute("DELETE FROM media WHERE id = ?", (row["id"],))
                conn.execute(
                    """UPDATE media SET repo_id = ?, path = ?, size = ?, mtime = ?, status = 'indexed',
                       missing_since = NULL WHERE id = ?""",
                    (row["repo_id"], row["path"], row["size"], row["mtime"], moved["id"]),
                )
            return "indexed"

        meta = metadata.run_exiftool(local)
        picked = metadata.pick_date(meta, row["path"], row["mtime"], row["kind"], settings.default_tz)
        fields = metadata.extract_fields(meta)
        key = thumbs.thumb_key(content_hash)
        result = thumbs.make_thumbs(local, row["kind"], fields.duration, settings.thumbs_dir, key)

    width = result.width or fields.width
    height = result.height or fields.height
    place = geocoder.lookup(fields.lat, fields.lon) if fields.lat is not None and fields.lon is not None else None
    is_screenshot = row["kind"] == "photo" and metadata.looks_like_screenshot(row["path"], fields.camera, width, height)

    dup = conn.execute(
        """SELECT MIN(id) AS id FROM media WHERE user_id = ? AND content_hash = ? AND id != ?
           AND status = 'indexed' AND dup_of IS NULL""",
        (row["user_id"], content_hash, row["id"]),
    ).fetchone()["id"]

    t = now()
    with transaction(conn):
        conn.execute(
            """UPDATE media SET content_hash = :hash, taken_local = :taken, tz_offset = :tz, date_source = :src,
                 lat = :lat, lon = :lon, place = :place, width = :w, height = :h, duration = :dur,
                 camera = :camera, thumb_key = :key, phash = :phash, sharpness = :sharp, brightness = :bright,
                 is_screenshot = :shot, dup_of = :dup, status = 'indexed', error = NULL, indexed_at = :t
               WHERE id = :id""",
            {
                "hash": content_hash, "taken": picked.taken_local, "tz": picked.tz_offset, "src": picked.source,
                "lat": fields.lat, "lon": fields.lon, "place": place, "w": width, "h": height,
                "dur": fields.duration, "camera": fields.camera, "key": key, "phash": result.phash,
                "sharp": result.sharpness, "bright": result.brightness, "shot": int(is_screenshot),
                "dup": dup, "t": t, "id": row["id"],
            },
        )
        if dup is None:
            enqueue_ai_jobs(conn, row["id"], row["mtime"], settings)
    return "indexed"


def stage_versions(settings: Settings) -> dict[str, str]:
    return {"embed": settings.clip_model_version, "faces": settings.face_model_version,
            "aesthetic": settings.aesthetic_model_version, "ocr": settings.ocr_model_version}


def enqueue_ai_jobs(conn: sqlite3.Connection, media_id: int, mtime: int | None, settings: Settings) -> None:
    """New photos first: anything older than 30 days is backfill (priority 1)."""
    priority = 1 if (mtime or 0) < now() - BACKFILL_AGE_SECONDS else 0
    t = now()
    versions = stage_versions(settings)
    for stage in AI_STAGES:
        conn.execute(
            """INSERT INTO jobs (media_id, stage, model_version, priority, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'pending', ?, ?)
               ON CONFLICT(media_id, stage, model_version) DO UPDATE SET
                 status = 'pending', attempts = 0, error = NULL, updated_at = excluded.updated_at""",
            (media_id, stage, versions[stage], priority, t, t),
        )
