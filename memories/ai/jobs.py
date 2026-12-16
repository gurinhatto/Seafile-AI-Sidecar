"""AI job queue: one job at a time, oldest first, new photos before backfill.

Resumable: a job is marked 'running' only while it runs; on start the worker
puts any 'running' job back to 'pending'. Finished jobs are 'done' and never
repeat for the same model_version. Errors are stored and retried up to
MAX_JOB_ATTEMPTS.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

import numpy as np
from PIL import Image

from ..config import Settings
from ..db import now, transaction
from ..indexer.thumbs import thumb_path
from . import captions
from . import people as people_mod

log = logging.getLogger(__name__)


class AIModels:
    """Loads models lazily; stages whose files are missing stay disabled."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._clip = None
        self._tags = None
        self._faces = None
        self._aesthetic = None
        self._ocr = None
        self._loaded = False

    def load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        from .clip import Clip
        from .faces import FaceModel

        clip = Clip(self.settings)
        if clip.image_ready:
            self._clip = clip
            if clip.text_ready:
                from .tags import TagModel

                self._tags = TagModel(clip)
        faces = FaceModel(self.settings)
        if faces.ready:
            self._faces = faces
        from .aesthetic import AestheticModel

        aesthetic = AestheticModel(self.settings)
        if aesthetic.ready:
            self._aesthetic = aesthetic
        from .ocr import OcrModel

        ocr = OcrModel(self.settings)
        if ocr.ready:
            self._ocr = ocr

    def enabled_stages(self) -> list[str]:
        self.load()
        out = []
        if self._clip is not None:
            out.append("embed")
        if self._faces is not None:
            out.append("faces")
        if self._aesthetic is not None:
            out.append("aesthetic")
        if self._ocr is not None:
            out.append("ocr")
        return out


def ensure_jobs(conn: sqlite3.Connection, settings: Settings, stages: list[str]) -> int:
    """Queue jobs for photos indexed before a stage's model was installed (as backfill)."""
    from ..indexer.process import stage_versions

    versions = stage_versions(settings)
    added = 0
    t = now()
    for stage in stages:
        added += conn.execute(
            """INSERT OR IGNORE INTO jobs (media_id, stage, model_version, priority, status, created_at, updated_at)
               SELECT m.id, ?, ?, 1, 'pending', ?, ? FROM media m
               WHERE m.status = 'indexed' AND m.dup_of IS NULL""",
            (stage, versions[stage], t, t),
        ).rowcount
    return added


def reset_running(conn: sqlite3.Connection) -> int:
    return conn.execute("UPDATE jobs SET status = 'pending' WHERE status = 'running'").rowcount


def is_idle(threshold: float) -> bool:
    try:
        return os.getloadavg()[0] < threshold
    except OSError:
        return True


def pick_job(conn: sqlite3.Connection, stages: list[str], allow_backfill: bool) -> sqlite3.Row | None:
    if not stages:
        return None
    marks = ",".join("?" * len(stages))
    prio = "" if allow_backfill else "AND j.priority <= 0"  # below 0: moved to the top on the admin page
    return conn.execute(
        f"""SELECT j.*, m.user_id, m.thumb_key FROM jobs j JOIN media m ON m.id = j.media_id
            WHERE j.status = 'pending' AND j.stage IN ({marks}) {prio}
              AND m.status = 'indexed' AND m.thumb_key IS NOT NULL
            ORDER BY j.priority, j.id LIMIT 1""",
        stages,
    ).fetchone()


def run_one(conn: sqlite3.Connection, models: AIModels, allow_backfill: bool) -> bool:
    """Run the next job. Returns False when there is nothing to do."""
    job = pick_job(conn, models.enabled_stages(), allow_backfill)
    if job is None:
        return False
    conn.execute("UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?", (now(), job["id"]))
    try:
        img_path = thumb_path(models.settings.thumbs_dir, job["thumb_key"], 1024)
        with Image.open(img_path) as im:
            img = im.convert("RGB")
        if job["stage"] == "embed":
            _embed(conn, job, img, models)
        elif job["stage"] == "faces":
            _faces(conn, job, img, models)
        elif job["stage"] == "aesthetic":
            score = models._aesthetic.score(img)
            conn.execute("UPDATE media SET aesthetic = ? WHERE id = ?", (round(score, 3), job["media_id"]))
        elif job["stage"] == "ocr":
            store_text(conn, job["media_id"], job["model_version"], models._ocr.text(img))
        conn.execute("UPDATE jobs SET status = 'done', error = NULL, updated_at = ? WHERE id = ?", (now(), job["id"]))
    except Exception as e:
        attempts = job["attempts"] + 1
        status = "error" if attempts >= models.settings.max_job_attempts else "pending"
        log.warning("job %s (%s, media %s) failed: %s", job["id"], job["stage"], job["media_id"], e)
        conn.execute(
            "UPDATE jobs SET status = ?, attempts = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, attempts, f"{type(e).__name__}: {e}"[:500], now(), job["id"]),
        )
    return True


def store_text(conn: sqlite3.Connection, media_id: int, model_version: str, text: str) -> None:
    """Save a photo's OCR text; a photo without text keeps an empty row (so it is not read again)."""
    with transaction(conn):
        conn.execute(
            """INSERT INTO media_text (media_id, model_version, text) VALUES (?, ?, ?)
               ON CONFLICT(media_id) DO UPDATE SET model_version = excluded.model_version, text = excluded.text""",
            (media_id, model_version, text),
        )
        captions.refresh_fts(conn, media_id)  # the search text holds the caption too


def _embed(conn: sqlite3.Connection, job: sqlite3.Row, img: Image.Image, models: AIModels) -> None:
    emb = models._clip.encode_image(img)
    tags = models._tags.tags(emb) if models._tags else []
    aesthetic = models._tags.aesthetic(emb) if models._tags else None
    with transaction(conn):
        conn.execute(
            """INSERT INTO embeddings (media_id, user_id, model_version, vec, aesthetic) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(media_id) DO UPDATE SET model_version = excluded.model_version,
                 vec = excluded.vec, aesthetic = excluded.aesthetic""",
            (job["media_id"], job["user_id"], job["model_version"], emb.astype(np.float16).tobytes(), aesthetic),
        )
        conn.execute("DELETE FROM tags WHERE media_id = ?", (job["media_id"],))
        conn.executemany(
            "INSERT INTO tags (media_id, label, score) VALUES (?, ?, ?)",
            [(job["media_id"], label, score) for label, score in tags],
        )
        captions.apply_tags(conn, job["media_id"])  # the curator's checks stay on top of new CLIP tags


def _faces(conn: sqlite3.Connection, job: sqlite3.Row, img: Image.Image, models: AIModels) -> None:
    faces = models._faces.analyze(img)
    w, h = img.size
    with transaction(conn):
        # The file changed or the model changed: old faces are no longer valid. Names stay on people.
        conn.execute("DELETE FROM faces WHERE media_id = ?", (job["media_id"],))
        cache: dict = {}
        for f in faces:
            x1, y1, x2, y2 = f.box
            face_id = conn.execute(
                """INSERT INTO faces (media_id, user_id, x, y, w, h, det_score, embedding, model_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job["media_id"], job["user_id"], x1 / w, y1 / h, (x2 - x1) / w, (y2 - y1) / h, f.score,
                 f.embedding.astype(np.float32).tobytes(), job["model_version"]),
            ).lastrowid
            people_mod.assign_new_face(
                conn, job["user_id"], face_id, f.embedding, models.settings.face_assign_similarity, cache
            )


def queue_stats(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
    out = {r["status"]: r["n"] for r in rows}
    out["index_pending"] = conn.execute("SELECT COUNT(*) FROM media WHERE status = 'new'").fetchone()[0]
    return out


def face_crop(thumbs_dir: Path, thumb_key: str, face: sqlite3.Row, size: int = 256) -> Image.Image:
    with Image.open(thumb_path(thumbs_dir, thumb_key, 1024)) as im:
        img = im.convert("RGB")
    W, H = img.size
    cx, cy = (face["x"] + face["w"] / 2) * W, (face["y"] + face["h"] / 2) * H
    side = max(face["w"] * W, face["h"] * H) * 1.6
    box = (int(max(0, cx - side / 2)), int(max(0, cy - side / 2)), int(min(W, cx + side / 2)), int(min(H, cy + side / 2)))
    crop = img.crop(box)
    crop.thumbnail((size, size))
    return crop
