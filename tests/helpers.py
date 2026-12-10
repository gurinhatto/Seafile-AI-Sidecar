from __future__ import annotations

import itertools
import sqlite3

_n = itertools.count(1)


def add_user(conn: sqlite3.Connection, email: str) -> int:
    return conn.execute("INSERT INTO users (email, created_at) VALUES (?, 0)", (email,)).lastrowid


def add_media(conn: sqlite3.Connection, user_id: int, taken: str, kind: str = "photo", **kw) -> int:
    n = next(_n)
    fields = {
        "user_id": user_id, "repo_id": "r", "path": f"/m{n}.jpg", "kind": kind, "size": n, "mtime": n,
        "taken_local": taken, "date_source": "exif", "status": "indexed", "thumb_key": f"aa/{n}",
        "sharpness": 100.0, "brightness": 0.5, "content_hash": f"h{n}",
    }
    fields.update(kw)
    cols = ",".join(fields)
    marks = ",".join("?" * len(fields))
    return conn.execute(f"INSERT INTO media ({cols}) VALUES ({marks})", tuple(fields.values())).lastrowid
