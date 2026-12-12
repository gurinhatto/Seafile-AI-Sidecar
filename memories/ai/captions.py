"""Captions and checked tags from the curator's language model (database side only).

The language model does two things for a photo:
- writes a one-sentence caption, searchable like text in the photo;
- checks the fast CLIP labels: it confirms or adds labels from a fixed list, and
  names the CLIP labels that are wrong.

Its labels live in media_caption and are applied on top of the tags table:
confirmed or added labels get LLM_TAG_SCORE, rejected ones drop to REJECTED_SCORE,
below every threshold. The CLIP stage rewrites the tags table when it runs again,
so it calls apply_tags() afterwards and the model's checks survive.
"""

from __future__ import annotations

import json
import sqlite3

from ..db import now, transaction
from .tags import PROMPTS

# Labels the model may add beyond the CLIP prompts. Free words go into the caption instead,
# so the chip row stays a short list of things people actually filter by.
EXTRA_TAGS = [
    "wedding", "graduation", "concert", "hiking", "garden", "flowers", "cooking", "pool", "boat", "airplane",
    "christmas", "football", "church", "museum", "market", "picnic", "camping", "kids", "art", "music",
    "dance", "rain", "waterfall", "desert", "lake", "river", "farm", "wildlife", "fireworks", "school",
]
LLM_TAG_SCORE = 0.9
REJECTED_SCORE = 0.05
MAX_TAGS = 6
MAX_CAPTION = 200


def vocabulary() -> list[str]:
    return list(dict.fromkeys([*PROMPTS, *EXTRA_TAGS]))


def clean_labels(values, allowed: set[str], limit: int = MAX_TAGS) -> list[str]:
    from ..taglist import canonical

    out: list[str] = []
    for v in values if isinstance(values, list) else []:
        if isinstance(v, str):
            c = canonical(v)
            if c in allowed and c not in out:
                out.append(c)
    return out[:limit]


def save(conn: sqlite3.Connection, media_id: int, model_version: str, caption: str,
         tags: list[str], rejected: list[str]) -> None:
    caption = " ".join(caption.split())[:MAX_CAPTION]
    with transaction(conn):
        conn.execute(
            """INSERT INTO media_caption (media_id, model_version, caption, tags, rejected, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(media_id) DO UPDATE SET model_version = excluded.model_version, caption = excluded.caption,
                 tags = excluded.tags, rejected = excluded.rejected, updated_at = excluded.updated_at""",
            (media_id, model_version, caption, json.dumps(tags), json.dumps(rejected), now()),
        )
        apply_tags(conn, media_id)
        refresh_fts(conn, media_id)


def apply_tags(conn: sqlite3.Connection, media_id: int) -> None:
    """Put the model's checks on top of the tags table (call inside a transaction)."""
    row = conn.execute("SELECT tags, rejected FROM media_caption WHERE media_id = ?", (media_id,)).fetchone()
    if row is None:
        return
    for label in json.loads(row["tags"]):
        conn.execute(
            """INSERT INTO tags (media_id, label, score) VALUES (?, ?, ?)
               ON CONFLICT(media_id, label) DO UPDATE SET score = MAX(score, excluded.score)""",
            (media_id, label, LLM_TAG_SCORE),
        )
    for label in json.loads(row["rejected"]):
        conn.execute("UPDATE tags SET score = MIN(score, ?) WHERE media_id = ? AND label = ?",
                     (REJECTED_SCORE, media_id, label))


def refresh_fts(conn: sqlite3.Connection, media_id: int) -> None:
    """The photo's search text: text read in the photo (OCR) plus its caption."""
    parts = []
    t = conn.execute("SELECT text FROM media_text WHERE media_id = ?", (media_id,)).fetchone()
    if t and t["text"]:
        parts.append(t["text"])
    c = conn.execute("SELECT caption FROM media_caption WHERE media_id = ?", (media_id,)).fetchone()
    if c and c["caption"]:
        parts.append(c["caption"])
    conn.execute("DELETE FROM media_fts WHERE rowid = ?", (media_id,))
    if parts:
        conn.execute("INSERT INTO media_fts (rowid, body) VALUES (?, ?)", (media_id, "\n".join(parts)))


def captions_for(conn: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in conn.execute(
            f"SELECT media_id, caption FROM media_caption WHERE media_id IN ({','.join('?' * len(chunk))})", chunk
        ):
            if r["caption"]:
                out[r["media_id"]] = r["caption"]
    return out
