"""Phase 3: search by meaning, people, tags."""

from __future__ import annotations

import calendar
import io
import sqlite3
import threading

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from .. import timeline as tl
from ..ai import people as people_mod
from ..ai.jobs import face_crop
from ..ai.search import shared_index as _index
from ..auth import CurrentUser, current_user, get_db
from ..config import get_settings
from ..db import transaction

router = APIRouter(tags=["ai"])

_clip = None
_clip_lock = threading.Lock()


def text_encoder():
    """The text half of CLIP, loaded on first search. None when the model is not installed."""
    global _clip
    with _clip_lock:
        if _clip is None:
            from ..ai.clip import Clip

            _clip = Clip(get_settings(), load_image=False, load_text=True)
    return _clip if _clip.text_ready else None


# Words the app's chips send, mapped to tag labels.
TAG_ALIASES = {"dog": "pets", "dogs": "pets", "cat": "pets", "cats": "pets", "pet": "pets",
               "sunsets": "sunset", "birthdays": "birthday", "beaches": "beach", "mountains": "mountain"}
MONTHS = {m.lower(): f"{i:02d}" for i, m in enumerate(calendar.month_name) if m}


def text_search(conn: sqlite3.Connection, user_id: int, q: str, allowed: set[int] | None, limit: int) -> list[int]:
    """Search without CLIP: every word must match a tag, place, folder or file name, year or month."""
    words = [w for w in q.lower().replace(",", " ").split() if w][:6]
    if not words:
        return []
    clauses, params = [], [user_id]
    for w in words:
        like = f"%{w}%"
        conds = ["lower(COALESCE(m.place, '')) LIKE ?", "lower(m.path) LIKE ?",
                 "m.id IN (SELECT media_id FROM tags WHERE label = ? AND score >= ?)"]
        p: list = [like, like, TAG_ALIASES.get(w, w), tl.TAG_MIN_SCORE]
        if w.isdigit() and len(w) == 4:
            conds.append("substr(m.taken_local, 1, 4) = ?")
            p.append(w)
        if w in MONTHS:
            conds.append("substr(m.taken_local, 6, 2) = ?")
            p.append(MONTHS[w])
        clauses.append("(" + " OR ".join(conds) + ")")
        params += p
    rows = conn.execute(
        f"""SELECT m.id FROM media m WHERE m.user_id = ? AND {tl.VISIBLE} AND {" AND ".join(clauses)}
            ORDER BY m.taken_local DESC LIMIT ?""",
        (*params, limit * 4),
    ).fetchall()
    return [r[0] for r in rows if allowed is None or r[0] in allowed][:limit]


def _filter_ids(conn: sqlite3.Connection, user_id: int, year: int | None, place: str | None,
                person: int | None, kind: str | None, tag: str | None) -> set[int] | None:
    clauses, params = [], [user_id]
    if year:
        clauses.append("substr(m.taken_local, 1, 4) = ?")
        params.append(f"{year:04d}")
    if place:
        clauses.append("m.place = ?")
        params.append(place)
    if kind:
        clauses.append("m.kind = ?")
        params.append(kind)
    if person:
        clauses.append("m.id IN (SELECT media_id FROM faces WHERE person_id = ? AND user_id = ? AND removed = 0)")
        params += [person, user_id]
    if tag:
        clauses.append("m.id IN (SELECT media_id FROM tags WHERE label = ?)")
        params.append(tag)
    if not clauses:
        return None
    rows = conn.execute(
        f"SELECT m.id FROM media m WHERE m.user_id = ? AND {tl.VISIBLE} AND " + " AND ".join(clauses), params
    ).fetchall()
    return {r[0] for r in rows}


@router.get("/search")
def search(
    q: str = Query(..., min_length=1, max_length=200),
    year: int | None = None,
    place: str | None = None,
    person: int | None = None,
    kind: str | None = Query(None, pattern="^(photo|video)$"),
    tag: str | None = None,
    limit: int = Query(60, ge=1, le=300),
    user: CurrentUser = Depends(current_user),
    conn: sqlite3.Connection = Depends(get_db),
):
    allowed = _filter_ids(conn, user.id, year, place, person, kind, tag)
    if allowed is not None and not allowed:
        return {"query": q, "mode": "none", "items": []}
    clip = text_encoder()
    hits: list[tuple[int, float]] = []
    if clip is not None:
        hits = _index.search(conn, user.id, clip.version, clip.encode_text([q])[0], allowed, limit)
    mode = "semantic"
    if not hits:  # no model yet, or no photo embedded yet: match words instead
        mode = "text"
        hits = [(mid, 0.0) for mid in text_search(conn, user.id, q, allowed, limit)]
    rows = [r for r in tl.list_media(conn, user.id, [mid for mid, _ in hits])
            if r["status"] == "indexed" and r["dup_of"] is None]
    scores = dict(hits)
    items = tl.media_list(conn, rows)
    for j in items:
        j["score"] = round(scores[j["id"]], 4)
    return {"query": q, "mode": mode, "items": items}


@router.get("/tags")
def tags(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        f"""SELECT t.label, COUNT(*) AS n FROM tags t JOIN media m ON m.id = t.media_id
            WHERE m.user_id = ? AND {tl.VISIBLE} GROUP BY t.label ORDER BY n DESC""",
        (user.id,),
    ).fetchall()
    return {"tags": [{"label": r["label"], "count": r["n"]} for r in rows]}


# -- people ------------------------------------------------------------------------


def _person_json(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "name": r["name"], "hidden": bool(r["hidden"]), "count": r["n"],
        "cover_face": r["cover_face_id"],
        "cover_thumb": f"/memories/v1/faces/{r['cover_face_id']}/thumb" if r["cover_face_id"] else None,
    }


@router.get("/people")
def list_people(include_hidden: bool = False, min_photos: int = Query(2, ge=1),
                user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        """SELECT p.*, COUNT(DISTINCT f.media_id) AS n FROM people p
           LEFT JOIN faces f ON f.person_id = p.id AND f.removed = 0
           WHERE p.user_id = ? AND (? OR p.hidden = 0)
           GROUP BY p.id HAVING n >= ? OR p.name IS NOT NULL
           ORDER BY p.name IS NULL, n DESC""",
        (user.id, int(include_hidden), min_photos),
    ).fetchall()
    return {"people": [_person_json(r) for r in rows]}


class PersonPatch(BaseModel):
    name: str | None = None
    hidden: bool | None = None
    merge_into: int | None = None


def _own_person(conn: sqlite3.Connection, user_id: int, person_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM people WHERE id = ? AND user_id = ?", (person_id, user_id)).fetchone()
    if row is None:
        raise HTTPException(404, "not found")
    return row


@router.patch("/people/{person_id}")
def patch_person(person_id: int, body: PersonPatch, user: CurrentUser = Depends(current_user),
                 conn: sqlite3.Connection = Depends(get_db)):
    """Rename, hide, or merge this person into another one."""
    _own_person(conn, user.id, person_id)
    with transaction(conn):
        if body.merge_into is not None:
            if body.merge_into == person_id:
                raise HTTPException(400, "cannot merge a person into themselves")
            _own_person(conn, user.id, body.merge_into)
            people_mod.merge(conn, user.id, person_id, body.merge_into)
            person_id = body.merge_into
        fields = body.model_dump(exclude_unset=True)
        if "name" in fields:
            name = (body.name or "").strip() or None
            people_mod.rename(conn, user.id, person_id, name)
        if body.hidden is not None:
            conn.execute("UPDATE people SET hidden = ? WHERE id = ? AND user_id = ?", (int(body.hidden), person_id, user.id))
    row = conn.execute(
        """SELECT p.*, COUNT(DISTINCT f.media_id) AS n FROM people p
           LEFT JOIN faces f ON f.person_id = p.id AND f.removed = 0 WHERE p.id = ? GROUP BY p.id""",
        (person_id,),
    ).fetchone()
    return _person_json(row)


@router.get("/people/{person_id}/media")
def person_media(person_id: int, cursor: str | None = None, limit: int = Query(200, ge=1, le=500),
                 user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    _own_person(conn, user.id, person_id)
    params: dict = {"u": user.id, "p": person_id, "lim": limit + 1}
    where = ""
    if cursor:
        try:
            params["ct"], params["cid"] = tl.decode_cursor(cursor)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, "bad cursor") from None
        where = "AND (m.taken_local < :ct OR (m.taken_local = :ct AND m.id < :cid))"
    rows = conn.execute(
        f"""SELECT m.* FROM media m WHERE m.user_id = :u AND {tl.VISIBLE}
            AND m.id IN (SELECT media_id FROM faces WHERE person_id = :p AND removed = 0) {where}
            ORDER BY m.taken_local DESC, m.id DESC LIMIT :lim""",
        params,
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": tl.media_list(conn, rows),
        "next_cursor": tl.encode_cursor(rows[-1]["taken_local"], rows[-1]["id"]) if more and rows else None,
    }


@router.delete("/people/{person_id}/faces/{face_id}")
def remove_face(person_id: int, face_id: int, user: CurrentUser = Depends(current_user),
                conn: sqlite3.Connection = Depends(get_db)):
    """'This is not them': the face leaves the person and is never auto-assigned again."""
    _own_person(conn, user.id, person_id)
    with transaction(conn):
        if not people_mod.remove_face(conn, user.id, person_id, face_id):
            raise HTTPException(404, "not found")
    return {"ok": True}


@router.get("/faces/{face_id}/thumb")
def face_thumb(face_id: int, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    face = conn.execute(
        "SELECT f.*, m.thumb_key FROM faces f JOIN media m ON m.id = f.media_id WHERE f.id = ? AND f.user_id = ?",
        (face_id, user.id),
    ).fetchone()
    if face is None or not face["thumb_key"]:
        raise HTTPException(404, "not found")
    s = get_settings()
    cache = s.cache_dir / "faces" / f"{face_id}.webp"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        face_crop(s.thumbs_dir, face["thumb_key"], face).save(buf, "WEBP", quality=85)
        cache.write_bytes(buf.getvalue())
    return Response(cache.read_bytes(), media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})
