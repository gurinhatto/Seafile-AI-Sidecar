"""Phase 3: search by meaning, people, tags."""

from __future__ import annotations

import calendar
import io
import sqlite3
import threading

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from .. import taglist
from .. import timeline as tl
from ..ai import people as people_mod
from ..ai.jobs import face_crop
from ..ai.search import shared_index as _index
from ..auth import CurrentUser, current_user, get_db
from ..config import get_settings
from ..db import transaction
from ..fts import fts_query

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


MONTHS = {m.lower(): f"{i:02d}" for i, m in enumerate(calendar.month_name) if m}
STOPWORDS = {"in", "of", "the", "at", "from", "on", "and", "my", "a", "an", "with"}


def _words(q: str) -> list[str]:
    return [w for w in q.lower().replace(",", " ").split() if w and w not in STOPWORDS][:6]


def structured(conn: sqlite3.Connection, user_id: int, q: str) -> bool:
    """True when every word is a tag, a place, a year or a month: match those exactly, not by meaning."""
    words = _words(q)
    if not words:
        return False
    for w in words:
        if (w.isdigit() and len(w) == 4) or w in MONTHS or taglist.known(conn, user_id, taglist.canonical(w)):
            continue
        if conn.execute(f"SELECT 1 FROM media m WHERE m.user_id = ? AND {tl.VISIBLE} AND lower(m.place) LIKE ? LIMIT 1",
                        (user_id, f"%{w}%")).fetchone():
            continue
        return False
    return True


def text_in_photo_hits(conn: sqlite3.Connection, user_id: int, q: str, allowed: set[int] | None, limit: int) -> list[int]:
    """Photos whose OCR text contains every word, best match first."""
    words = _words(q)
    if not words:
        return []
    try:
        rows = conn.execute(
            f"""SELECT m.id FROM media_fts JOIN media m ON m.id = media_fts.rowid
                WHERE media_fts MATCH ? AND m.user_id = ? AND {tl.VISIBLE}
                ORDER BY bm25(media_fts) LIMIT ?""",
            (fts_query(words), user_id, limit * 4),
        ).fetchall()
    except sqlite3.OperationalError:  # a word made only of punctuation
        return []
    return [r[0] for r in rows if allowed is None or r[0] in allowed][:limit]


def tag_hits(conn: sqlite3.Connection, user_id: int, tag: str, allowed: set[int] | None, limit: int) -> list[int]:
    rows = conn.execute(
        f"""SELECT m.id FROM media m JOIN tags t ON t.media_id = m.id
            WHERE m.user_id = ? AND {tl.VISIBLE} AND t.label = ? AND t.score >= ?
            ORDER BY t.score DESC, m.taken_local DESC""",
        (user_id, tag, tl.TAG_MIN_SCORE),
    ).fetchall()
    return [r[0] for r in rows if allowed is None or r[0] in allowed][:limit]


def text_search(conn: sqlite3.Connection, user_id: int, q: str, allowed: set[int] | None, limit: int) -> list[int]:
    """Search without CLIP: every word must match a tag, place, folder or file name, year or month."""
    words = _words(q)
    if not words:
        return []
    clauses, params = [], [user_id]
    for w in words:
        like = f"%{w}%"
        conds = ["lower(COALESCE(m.place, '')) LIKE ?", "lower(m.path) LIKE ?",
                 "m.id IN (SELECT media_id FROM tags WHERE label = ? AND score >= ?)"]
        p: list = [like, like, taglist.canonical(w), tl.TAG_MIN_SCORE]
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
        clauses.append("m.id IN (SELECT media_id FROM tags WHERE label = ? AND score >= ?)")
        params += [taglist.canonical(tag), tl.TAG_MIN_SCORE]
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
    hits: list[tuple[int, float]] = []
    tag = taglist.canonical(q)
    if taglist.known(conn, user.id, tag):  # a chip from /tags: exactly the photos it counts
        mode = "tag"
        hits = [(mid, 1.0) for mid in tag_hits(conn, user.id, tag, allowed, limit)]
    elif structured(conn, user.id, q):  # places, years, months
        mode = "text"
        hits = [(mid, 0.0) for mid in text_search(conn, user.id, q, allowed, limit)]
    else:
        mode = "semantic"
        clip = text_encoder()
        if clip is not None:
            hits = _index.search(conn, user.id, clip.version, clip.encode_text([q])[0], allowed, limit)
    if not hits and mode == "semantic":  # no model yet, or no photo embedded yet: match words instead
        mode = "text"
        hits = [(mid, 0.0) for mid in text_search(conn, user.id, q, allowed, limit)]
    if mode != "tag":  # photos that show the words (receipts, signs, documents) come first
        in_photo = text_in_photo_hits(conn, user.id, q, allowed, limit)
        if in_photo:
            seen = set(in_photo)
            hits = ([(mid, 1.0) for mid in in_photo] + [h for h in hits if h[0] not in seen])[:limit]
    rows = [r for r in tl.list_media(conn, user.id, [mid for mid, _ in hits])
            if r["status"] == "indexed" and r["dup_of"] is None]
    scores = dict(hits)
    items = tl.media_list(conn, rows)
    for j in items:
        j["score"] = round(scores[j["id"]], 4)
    return {"query": q, "mode": mode, "items": items}


@router.get("/tags")
def tags(limit: int = Query(taglist.DEFAULT_LIMIT, ge=1, le=taglist.MAX_LIMIT),
         user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """Labels in this person's photos, most photos first. Empty without Phase 3."""
    return {"items": taglist.tag_list(conn, user.id, limit)}


@router.get("/tags/{tag_id}/items")
def tag_items(tag_id: str, cursor: str | None = None, limit: int = Query(300, ge=1, le=500),
              user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    try:
        page = taglist.tag_items(conn, user.id, taglist.canonical(tag_id), cursor, limit)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "bad cursor") from None
    if page is None:
        raise HTTPException(404, "unknown tag")
    return page


# -- people ------------------------------------------------------------------------


NAMING_MIN_PHOTOS = 5  # same as the curator's: people with this many photos are asked about


def _person_json(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"], "name": r["name"], "hidden": bool(r["hidden"]), "count": r["n"],
        # The album's title: the name, else the curator's suggestion (never a name), else null.
        "album_title": r["name"] or r["album_title"],
        "suggested_title": r["album_title"],
        # The app asks "Who is this?" for these; answering is PATCH {"name"}, "not now" is {"skip_naming": true}.
        "ask_name": r["name"] is None and not r["naming_skipped"] and not r["hidden"] and r["n"] >= NAMING_MIN_PHOTOS,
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


@router.get("/people/naming")
def people_to_name(limit: int = Query(3, ge=1, le=20), user: CurrentUser = Depends(current_user),
                   conn: sqlite3.Connection = Depends(get_db)):
    """People worth a name, most photos first: the app asks the user who they are."""
    rows = conn.execute(
        """SELECT p.*, COUNT(DISTINCT f.media_id) AS n FROM people p
           JOIN faces f ON f.person_id = p.id AND f.removed = 0
           WHERE p.user_id = ? AND p.name IS NULL AND p.hidden = 0 AND p.naming_skipped = 0
           GROUP BY p.id HAVING n >= ? ORDER BY n DESC, p.id LIMIT ?""",
        (user.id, NAMING_MIN_PHOTOS, limit),
    ).fetchall()
    return {"people": [_person_json(r) for r in rows]}


class PersonPatch(BaseModel):
    name: str | None = None
    hidden: bool | None = None
    merge_into: int | None = None
    skip_naming: bool | None = None  # "not now": stop asking for this person's name


def _own_person(conn: sqlite3.Connection, user_id: int, person_id: int) -> int:
    """The user's live person for this id: an id deleted by a merge or a re-clustering leads
    to the person who now has those faces (the app may hold old ids). 404 otherwise."""
    pid = people_mod.resolve(conn, user_id, person_id)
    if pid is None:
        raise HTTPException(404, "not found")
    return pid


@router.patch("/people/{person_id}")
def patch_person(person_id: int, body: PersonPatch, user: CurrentUser = Depends(current_user),
                 conn: sqlite3.Connection = Depends(get_db)):
    """Rename, hide, merge this person into another one, or stop asking for their name."""
    if body.merge_into is not None and body.merge_into == person_id:
        raise HTTPException(400, "cannot merge a person into themselves")
    person_id = _own_person(conn, user.id, person_id)
    with transaction(conn):
        if body.merge_into is not None:
            target = _own_person(conn, user.id, body.merge_into)
            if target != person_id:  # equal only after following an old id: already merged
                people_mod.merge(conn, user.id, person_id, target)
            person_id = target
        fields = body.model_dump(exclude_unset=True)
        if "name" in fields:
            name = (body.name or "").strip() or None
            people_mod.rename(conn, user.id, person_id, name)
        if body.hidden is not None:
            conn.execute("UPDATE people SET hidden = ? WHERE id = ? AND user_id = ?", (int(body.hidden), person_id, user.id))
        if body.skip_naming is not None:
            conn.execute("UPDATE people SET naming_skipped = ? WHERE id = ? AND user_id = ?",
                         (int(body.skip_naming), person_id, user.id))
    row = conn.execute(
        """SELECT p.*, COUNT(DISTINCT f.media_id) AS n FROM people p
           LEFT JOIN faces f ON f.person_id = p.id AND f.removed = 0 WHERE p.id = ? GROUP BY p.id""",
        (person_id,),
    ).fetchone()
    return _person_json(row)


@router.get("/people/{person_id}/media")
def person_media(person_id: int, cursor: str | None = None, limit: int = Query(200, ge=1, le=500),
                 user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    person_id = _own_person(conn, user.id, person_id)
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


def _person_by_id(conn: sqlite3.Connection, person_id: int) -> dict | None:
    row = conn.execute(
        """SELECT p.*, COUNT(DISTINCT f.media_id) AS n FROM people p
           LEFT JOIN faces f ON f.person_id = p.id AND f.removed = 0 WHERE p.id = ? GROUP BY p.id""",
        (person_id,),
    ).fetchone()
    return _person_json(row) if row else None


@router.delete("/people/{person_id}/faces/{face_id}")
def remove_face(person_id: int, face_id: int, user: CurrentUser = Depends(current_user),
                conn: sqlite3.Connection = Depends(get_db)):
    """'This is not them' for one face. Remembered: never given to this person again, and
    used to judge new faces. The face may go to the next most similar person right away."""
    person_id = _own_person(conn, user.id, person_id)
    with transaction(conn):
        moved = people_mod.reject_faces(conn, user.id, person_id, [face_id], get_settings().face_assign_similarity)
    if face_id not in moved:
        raise HTTPException(404, "not found")
    return {"ok": True, "moved_to": moved[face_id]}


class FacesBody(BaseModel):
    face_ids: list[int] = []
    media_ids: list[int] = []  # whole photos: this person's faces in them


@router.post("/people/{person_id}/reject")
def reject(person_id: int, body: FacesBody, user: CurrentUser = Depends(current_user),
           conn: sqlite3.Connection = Depends(get_db)):
    """'Not this person' for several faces or photos at once (select mode in the person's album).
    Returns where each face went: another person's id, or null."""
    person_id = _own_person(conn, user.id, person_id)
    with transaction(conn):
        ids = body.face_ids + people_mod.faces_in_photos(conn, user.id, person_id, body.media_ids)
        moved = people_mod.reject_faces(conn, user.id, person_id, ids, get_settings().face_assign_similarity)
    return {"rejected": len(moved), "moved_to": {str(k): v for k, v in moved.items()},
            "person": _person_by_id(conn, person_id)}


@router.post("/people/{person_id}/faces")
def add_faces(person_id: int, body: FacesBody, user: CurrentUser = Depends(current_user),
              conn: sqlite3.Connection = Depends(get_db)):
    """'Yes, this is them' (a suggested face) or 'this is actually them' (moved from someone else)."""
    person_id = _own_person(conn, user.id, person_id)
    if body.media_ids:
        raise HTTPException(400, "give face_ids: a photo can show several people")
    with transaction(conn):
        done = people_mod.assign_faces(conn, user.id, person_id, body.face_ids)
    return {"added": len(done), "person": _person_by_id(conn, person_id)}


class MoveBody(FacesBody):
    to: int | None = None     # the person they really are
    name: str | None = None   # or a new person, with this name


@router.post("/people/{person_id}/move")
def move(person_id: int, body: MoveBody, user: CurrentUser = Depends(current_user),
         conn: sqlite3.Connection = Depends(get_db)):
    """'These are someone else' (select mode in the person's album): faces or whole photos go
    from this person to another one, or to a new person when `to` is left out. This person
    never gets them back from clustering, and the two are never suggested for merging."""
    person_id = _own_person(conn, user.id, person_id)
    if body.to is not None:
        body.to = _own_person(conn, user.id, body.to)
        if body.to == person_id:
            raise HTTPException(400, "pick another person")
    name = (body.name or "").strip() or None
    if body.to is not None and name:
        raise HTTPException(400, "give to or name, not both")
    with transaction(conn):
        ids = body.face_ids + people_mod.faces_in_photos(conn, user.id, person_id, body.media_ids)
        if not ids:
            raise HTTPException(400, "no faces of this person in the selection")
        target, done = people_mod.move_faces(conn, user.id, person_id, ids, body.to, name)
    return {"moved": len(done), "face_ids": done, "person": _person_by_id(conn, person_id),
            "to": _person_by_id(conn, target) if target is not None else None}


@router.get("/people/{person_id}/candidates")
def candidates(person_id: int, limit: int = Query(20, ge=1, le=100), user: CurrentUser = Depends(current_user),
               conn: sqlite3.Connection = Depends(get_db)):
    """'Is this them?': faces nobody has yet that look like this person, best first.
    Answer with POST /people/{id}/faces (yes) or POST /people/{id}/reject (no)."""
    person_id = _own_person(conn, user.id, person_id)
    faces = people_mod.face_candidates(conn, user.id, person_id, limit)
    media = {m["id"]: m for m in tl.media_by_ids(conn, user.id, [m for _, m, _ in faces])}
    return {"faces": [
        {"face_id": f, "media_id": m, "similarity": round(sim, 3),
         "face_thumb": f"/memories/v1/faces/{f}/thumb", "media": media.get(m)}
        for f, m, sim in faces if m in media
    ]}


@router.get("/people/merge-suggestions")
def merge_suggestions(limit: int = Query(5, ge=1, le=20), user: CurrentUser = Depends(current_user),
                      conn: sqlite3.Connection = Depends(get_db)):
    """'Are these the same person?': pairs to merge (PATCH /people/{a} {"merge_into": b})
    or to keep apart (POST /people/{a}/distinct {"other": b})."""
    out = []
    for a, b, sim in people_mod.merge_suggestions(conn, user.id, limit):
        pa, pb = _person_by_id(conn, a), _person_by_id(conn, b)
        if pa and pb:
            out.append({"a": pa, "b": pb, "similarity": round(sim, 3)})
    return {"pairs": out}


class DistinctBody(BaseModel):
    other: int


@router.post("/people/{person_id}/distinct")
def distinct(person_id: int, body: DistinctBody, user: CurrentUser = Depends(current_user),
             conn: sqlite3.Connection = Depends(get_db)):
    """'These are different people': never suggest merging them again."""
    if body.other == person_id:
        raise HTTPException(400, "a person is not distinct from themselves")
    person_id = _own_person(conn, user.id, person_id)
    other = _own_person(conn, user.id, body.other)
    if other != person_id:  # equal only after following old ids: they were merged since
        people_mod.mark_distinct(conn, user.id, person_id, other)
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
