"""The labels found in one person's photos: the app's Gallery chips and Search suggestions.

GET /tags reads a per-user count table. The worker recomputes it after indexing and
AI work, never on a request (except the first one, when it was never computed).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import kv_get, kv_set, now, transaction
from .timeline import TAG_MIN_SCORE, VISIBLE, album_items, media_by_ids

TAG_MIN_PHOTOS = 3          # a label needs this many photos to be listed
GENERIC_SHARE = 0.8         # a label on more than this share of the photos does not filter anything
GENERIC_MIN_LIBRARY = 50    # ... judged only once there are this many photos
DEFAULT_LIMIT, MAX_LIMIT = 24, 100

# Chips the app computes itself, or labels that are not useful as a filter.
NOT_CHIPS = {"screenshot"}

# Words people use -> the label id. Stored labels go through the same map, so if the
# prompts ever split dog and cat, the chip row still shows one "Pets".
SYNONYMS = {
    "dog": "pets", "dogs": "pets", "puppy": "pets", "puppies": "pets", "cat": "pets", "cats": "pets",
    "kitten": "pets", "pet": "pets", "sea": "beach", "ocean": "beach", "beaches": "beach", "seaside": "beach",
    "sunsets": "sunset", "sunrise": "sunset", "birthdays": "birthday", "cake": "birthday",
    "mountains": "mountain", "hills": "mountain", "forest": "nature", "landscape": "nature",
    "meal": "food", "dinner": "food", "lunch": "food", "breakfast": "food", "cars": "car",
    "babies": "baby", "parties": "party", "documents": "document", "receipts": "receipt",
    "sports": "sport", "selfies": "selfie", "friend": "friends", "groups": "group",
}
LABELS = {"pets": "Pets", "selfie": "Selfies", "car": "Cars", "sport": "Sports", "group": "Groups",
          "document": "Documents", "receipt": "Receipts", "whiteboard": "Whiteboards", "meme": "Memes"}


def canonical(word: str) -> str:
    w = word.strip().lower()
    return SYNONYMS.get(w, w)


def label_text(tag_id: str) -> str:
    return LABELS.get(tag_id, tag_id.replace("_", " ").capitalize())


def _key(user_id: int) -> str:
    return f"tag_counts_at:{user_id}"


def recompute(conn: sqlite3.Connection, user_id: int) -> int:
    """Rebuild the user's count table. Returns the number of labels listed."""
    rows = conn.execute(
        f"""SELECT t.label, t.media_id, t.score, COALESCE(m.sharpness, 0) AS sharp, m.aesthetic
            FROM tags t JOIN media m ON m.id = t.media_id
            WHERE m.user_id = ? AND {VISIBLE} AND t.score >= ?""",
        (user_id, TAG_MIN_SCORE),
    ).fetchall()
    total = conn.execute(f"SELECT COUNT(*) FROM media m WHERE m.user_id = ? AND {VISIBLE}", (user_id,)).fetchone()[0]
    media: dict[str, set[int]] = {}
    best: dict[str, tuple[float, int]] = {}
    for r in rows:
        tag = canonical(r["label"])
        if tag in NOT_CHIPS:
            continue
        media.setdefault(tag, set()).add(r["media_id"])
        quality = (r["aesthetic"] or 5.0) / 10 + min(r["sharp"], 1000) / 2000
        rank = r["score"] * (1 + quality)
        if rank > best.get(tag, (-1.0, 0))[0]:
            best[tag] = (rank, r["media_id"])
    keep = {
        tag: ids for tag, ids in media.items()
        if len(ids) >= TAG_MIN_PHOTOS and not (total >= GENERIC_MIN_LIBRARY and len(ids) > GENERIC_SHARE * total)
    }
    with transaction(conn):
        conn.execute("DELETE FROM tag_counts WHERE user_id = ?", (user_id,))
        conn.executemany(
            "INSERT INTO tag_counts (user_id, label, count, cover_media_id) VALUES (?, ?, ?, ?)",
            [(user_id, tag, len(ids), best[tag][1]) for tag, ids in keep.items()],
        )
        kv_set(conn, _key(user_id), str(now()))
    return len(keep)


def recompute_all(conn: sqlite3.Connection) -> None:
    for (uid,) in conn.execute("SELECT id FROM users").fetchall():
        recompute(conn, uid)


def _ensure(conn: sqlite3.Connection, user_id: int) -> None:
    if kv_get(conn, _key(user_id)) is None:
        recompute(conn, user_id)


def tag_list(conn: sqlite3.Connection, user_id: int, limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    _ensure(conn, user_id)
    rows = conn.execute(
        "SELECT label, count, cover_media_id FROM tag_counts WHERE user_id = ? AND count >= ?",
        (user_id, TAG_MIN_PHOTOS),
    ).fetchall()
    rows = sorted(rows, key=lambda r: (-r["count"], label_text(r["label"])))[: max(1, min(limit, MAX_LIMIT))]
    covers = {m["id"]: m for m in media_by_ids(conn, user_id, [r["cover_media_id"] for r in rows if r["cover_media_id"]])}
    out = []
    for r in rows:
        item: dict[str, Any] = {"id": r["label"], "label": label_text(r["label"]), "count": r["count"]}
        if r["cover_media_id"] in covers:
            item["cover"] = covers[r["cover_media_id"]]
        out.append(item)
    return out


def known(conn: sqlite3.Connection, user_id: int, tag_id: str) -> bool:
    _ensure(conn, user_id)
    return conn.execute(
        "SELECT 1 FROM tag_counts WHERE user_id = ? AND label = ? AND count >= ?", (user_id, tag_id, TAG_MIN_PHOTOS)
    ).fetchone() is not None


def tag_items(conn: sqlite3.Connection, user_id: int, tag_id: str, cursor: str | None, limit: int) -> dict[str, Any] | None:
    if not known(conn, user_id, tag_id):
        return None
    page = album_items(conn, user_id, f"tag:{tag_id}", cursor, limit)
    assert page is not None
    return {"items": page["items"], "next_cursor": page["next_cursor"]}
