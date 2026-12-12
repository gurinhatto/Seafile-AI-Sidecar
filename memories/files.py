"""Files index for the app's Files area: types, sync from the crawler, queries.

Type rules match the app (lib/data/models.dart): groups video | document | other,
sub types pdf | word | excel | powerpoint | text | image | audio | archive | other.
Encrypted libraries are never indexed (the crawler skips them).
"""

from __future__ import annotations

import base64
import sqlite3
from typing import Any

VIDEO = {"mp4", "mov", "mkv", "avi", "webm", "m4v", "3gp"}
DOCUMENT = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "csv", "odt", "ods", "odp", "rtf"}
IMAGE = {"jpg", "jpeg", "png", "webp", "gif", "heic", "heif", "bmp"}
AUDIO = {"mp3", "wav", "flac", "m4a", "ogg", "aac"}
ARCHIVE = {"zip", "rar", "7z", "tar", "gz"}

TYPE_GROUPS = ("video", "document", "other")
SUB_TYPES = ("video", "pdf", "word", "excel", "powerpoint", "text", "image", "audio", "archive", "other")


def ext_of(name: str) -> str:
    n = name.lower()
    return n.rsplit(".", 1)[-1] if "." in n else ""


def classify(name: str) -> tuple[str, str, str]:
    """name -> (ext, type_group, sub_type)."""
    e = ext_of(name)
    if e in VIDEO:
        return e, "video", "video"
    if e in DOCUMENT:
        if e == "pdf":
            sub = "pdf"
        elif e in ("doc", "docx", "odt", "rtf"):
            sub = "word"
        elif e in ("xls", "xlsx", "csv", "ods"):
            sub = "excel"
        elif e in ("ppt", "pptx", "odp"):
            sub = "powerpoint"
        else:
            sub = "text"
        return e, "document", sub
    if e in IMAGE:
        return e, "other", "image"
    if e in AUDIO:
        return e, "other", "audio"
    if e in ARCHIVE:
        return e, "other", "archive"
    return e, "other", "other"


def sync_repo_files(conn: sqlite3.Connection, user_id: int, repo_id: str, files: list[dict]) -> None:
    """Make the files table match one library's listing (call inside a transaction)."""
    existing = {
        r["path"]: (r["id"], r["size"], r["mtime"])
        for r in conn.execute("SELECT id, path, size, mtime FROM files WHERE user_id = ? AND repo_id = ?", (user_id, repo_id))
    }
    seen = set()
    for f in files:
        path = f["path"]
        seen.add(path)
        name = path.rsplit("/", 1)[-1]
        row = existing.get(path)
        if row is None:
            ext, group, sub = classify(name)
            conn.execute(
                """INSERT INTO files (user_id, repo_id, path, name, ext, type_group, sub_type, size, mtime)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, repo_id, path, name, ext, group, sub, f.get("size"), f.get("mtime")),
            )
        elif row[1] != f.get("size") or row[2] != f.get("mtime"):
            conn.execute("UPDATE files SET size = ?, mtime = ? WHERE id = ?", (f.get("size"), f.get("mtime"), row[0]))
    gone = [v[0] for p, v in existing.items() if p not in seen]
    for i in range(0, len(gone), 500):
        chunk = gone[i : i + 500]
        conn.execute(f"DELETE FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk)


def drop_repo_files(conn: sqlite3.Connection, user_id: int, repo_id: str) -> None:
    conn.execute("DELETE FROM files WHERE user_id = ? AND repo_id = ?", (user_id, repo_id))


# -- queries -----------------------------------------------------------------------

FILE_SELECT = """SELECT f.*, r.name AS library, r.kind AS repo_kind FROM files f
                 LEFT JOIN repos r ON r.user_id = f.user_id AND r.repo_id = f.repo_id"""


def file_json(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "repo_id": r["repo_id"],
        "path": r["path"],
        "name": r["name"],
        "is_dir": False,
        "size": r["size"] or 0,
        "mtime": r["mtime"] or 0,
        "library": r["library"],
        "type": r["type_group"],
        "sub": r["sub_type"],
    }


def encode_cursor(mtime: int, file_id: int) -> str:
    return base64.urlsafe_b64encode(f"{mtime}|{file_id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[int, int]:
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    a, _, b = raw.partition("|")
    return int(a), int(b)


def recent(conn: sqlite3.Connection, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(f"{FILE_SELECT} WHERE f.user_id = ? ORDER BY f.mtime DESC, f.id DESC LIMIT ?", (user_id, limit))
    return [file_json(r) for r in rows]


def counts(conn: sqlite3.Connection, user_id: int) -> dict[str, int]:
    out = {g: 0 for g in TYPE_GROUPS}
    for r in conn.execute("SELECT type_group, COUNT(*) AS n FROM files WHERE user_id = ? GROUP BY type_group", (user_id,)):
        out[r["type_group"]] = r["n"]
    return out


def by_type(conn: sqlite3.Connection, user_id: int, type_group: str, sub: str | None, cursor: str | None,
            limit: int) -> dict[str, Any]:
    where = "f.user_id = :u AND f.type_group = :t"
    params: dict[str, Any] = {"u": user_id, "t": type_group, "lim": limit + 1}
    if sub:
        where += " AND f.sub_type = :s"
        params["s"] = sub
    if cursor:
        params["cm"], params["cid"] = decode_cursor(cursor)
        where += " AND (COALESCE(f.mtime, 0) < :cm OR (COALESCE(f.mtime, 0) = :cm AND f.id < :cid))"
    rows = conn.execute(
        f"{FILE_SELECT} WHERE {where} ORDER BY COALESCE(f.mtime, 0) DESC, f.id DESC LIMIT :lim", params
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = encode_cursor(rows[-1]["mtime"] or 0, rows[-1]["id"]) if more and rows else None
    return {"items": [file_json(r) for r in rows], "next_cursor": nxt}


def search(conn: sqlite3.Connection, user_id: int, q: str, limit: int = 100) -> list[dict[str, Any]]:
    """Name matches first (every word in the name or folder path), then documents whose text
    contains every word (best match first, with a "snippet" around the words)."""
    words = [w for w in q.lower().split() if w][:8]
    if not words:
        return []
    clauses = " AND ".join("lower(f.path) LIKE ? ESCAPE '\\'" for _ in words)
    params = [f"%{_escape(w)}%" for w in words]
    rows = conn.execute(
        f"""{FILE_SELECT} WHERE f.user_id = ? AND {clauses}
            ORDER BY (lower(f.name) LIKE ? ESCAPE '\\') DESC, f.mtime DESC LIMIT ?""",
        (user_id, *params, f"%{_escape(words[0])}%", limit),
    )
    out = [file_json(r) for r in rows]
    if len(out) < limit:
        seen = {f["id"] for f in out}
        for item in _text_matches(conn, user_id, words, limit):
            if item["id"] not in seen:
                out.append(item)
                if len(out) >= limit:
                    break
    return out


def _fts_query(words: list[str]) -> str:
    """Each word as a quoted prefix term: user text can never be FTS syntax."""
    return " ".join('"' + w.replace('"', '""') + '"*' for w in words)


def _text_matches(conn: sqlite3.Connection, user_id: int, words: list[str], limit: int) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            f"""SELECT f.*, r.name AS library, r.kind AS repo_kind,
                       snippet(file_fts, 0, '', '', '…', 12) AS snippet
                FROM file_fts JOIN files f ON f.id = file_fts.rowid
                LEFT JOIN repos r ON r.user_id = f.user_id AND r.repo_id = f.repo_id
                WHERE file_fts MATCH ? AND f.user_id = ?
                ORDER BY bm25(file_fts) LIMIT ?""",
            (_fts_query(words), user_id, limit),
        ).fetchall()
    except sqlite3.OperationalError:  # e.g. a word made only of punctuation
        return []
    out = []
    for r in rows:
        item = file_json(r)
        item["snippet"] = r["snippet"]
        out.append(item)
    return out


def _escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
