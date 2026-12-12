"""Text inside documents (PDF, Word, Excel, PowerPoint, OpenDocument, text) for file search.

The worker reads documents only when the Pi is idle, newest first. The file is
downloaded to a temp folder, its text goes into an FTS5 index, the file is deleted.
Old binary Office formats (.doc, .xls, .ppt) are skipped: no small, safe reader exists.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from .db import now, transaction
from .seafile import SeafileClient

log = logging.getLogger(__name__)

SUPPORTED = {"pdf", "docx", "xlsx", "pptx", "odt", "ods", "odp", "txt", "md", "csv", "rtf"}
MAX_CHARS = 200_000            # stored per file; enough for search
MAX_PDF_PAGES = 300
MAX_XML_BYTES = 50 << 20       # per zip member, against zip bombs
MAX_ATTEMPTS = 3

_ws = re.compile(r"\s+")


def _clean(text: str) -> str:
    return _ws.sub(" ", text).strip()[:MAX_CHARS]


def _xml_text(data: bytes, tags: set[str]) -> list[str]:
    """Text of the elements whose local name is in tags, one entry per element."""
    out = []
    for el in ET.fromstring(data).iter():
        if el.tag.rsplit("}", 1)[-1] in tags:
            out.append("".join(el.itertext()))
    return out


def _zip_members(z: zipfile.ZipFile, pattern: str) -> list[str]:
    rx = re.compile(pattern)
    names = [n for n in z.namelist() if rx.fullmatch(n)]
    return sorted(names, key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)])


def _read(z: zipfile.ZipFile, name: str) -> bytes:
    if z.getinfo(name).file_size > MAX_XML_BYTES:
        raise ValueError(f"{name} is too large")
    return z.read(name)


def _office(path: Path, ext: str) -> str:
    with zipfile.ZipFile(path) as z:
        if ext == "docx":
            parts = _zip_members(z, r"word/(document|header\d*|footer\d*|footnotes)\.xml")
            return " ".join(t for p in parts for t in _xml_text(_read(z, p), {"p"}))
        if ext == "pptx":
            parts = _zip_members(z, r"ppt/(slides/slide\d+|notesSlides/notesSlide\d+)\.xml")
            return " ".join(t for p in parts for t in _xml_text(_read(z, p), {"p"}))
        if ext == "xlsx":
            parts = _zip_members(z, r"xl/sharedStrings\.xml") + _zip_members(z, r"xl/worksheets/sheet\d+\.xml")
            # Shared strings hold the text; inline strings and numbers sit in the sheets.
            return " ".join(t for p in parts for t in _xml_text(_read(z, p), {"t", "v"}))
        # OpenDocument: all text lives in content.xml
        return " ".join(_xml_text(_read(z, "content.xml"), {"p", "h"}))


def _pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")  # many PDFs are "encrypted" with an empty password
        except Exception:
            raise ValueError("password-protected PDF") from None
    out = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        out.append(page.extract_text() or "")
        if sum(map(len, out)) > MAX_CHARS:
            break
    return " ".join(out)


def _decode(data: bytes) -> str:
    encodings = ("utf-16", "utf-8-sig") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",)
    for enc in encodings:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("latin-1")  # never fails: old Windows text files


def _rtf(data: bytes) -> str:
    text = _decode(data)
    text = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]).decode("cp1252", "replace"), text)
    text = re.sub(r"\{\\\*[^{}]*\}", " ", text)          # ignorable destinations
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?|\\[^a-zA-Z]", " ", text)  # control words and symbols
    return text.replace("{", " ").replace("}", " ")


def extract(path: Path, ext: str) -> str:
    """The searchable text of one document. Raises on files that cannot be read."""
    ext = ext.lower()
    if ext == "pdf":
        text = _pdf(path)
    elif ext in ("docx", "xlsx", "pptx", "odt", "ods", "odp"):
        text = _office(path, ext)
    elif ext == "rtf":
        text = _rtf(path.read_bytes()[: MAX_CHARS * 8])
    elif ext in ("txt", "md", "csv"):
        text = _decode(path.read_bytes()[: MAX_CHARS * 4])
    else:
        raise ValueError(f"unsupported type .{ext}")
    return _clean(html.unescape(text))


# -- worker ------------------------------------------------------------------------


def pending(conn: sqlite3.Connection, max_bytes: int, limit: int) -> list[sqlite3.Row]:
    """Readable documents whose current version has not been read yet, newest first."""
    marks = ",".join("?" * len(SUPPORTED))
    return conn.execute(
        f"""SELECT f.* FROM files f JOIN users u ON u.id = f.user_id
            LEFT JOIN file_text t ON t.file_id = f.id
            WHERE f.ext IN ({marks}) AND COALESCE(f.size, 0) <= ?
              AND u.token_enc IS NOT NULL AND u.needs_login = 0
              AND (t.file_id IS NULL
                   OR ((t.mtime IS NOT f.mtime OR t.size IS NOT f.size) AND t.status != 'error')
                   OR (t.status = 'error' AND t.attempts < ?
                       AND (t.mtime IS NOT f.mtime OR t.size IS NOT f.size OR t.updated_at < ?)))
            ORDER BY COALESCE(f.mtime, 0) DESC LIMIT ?""",
        (*sorted(SUPPORTED), max_bytes, MAX_ATTEMPTS, now() - 3600, limit),
    ).fetchall()


def store(conn: sqlite3.Connection, f: sqlite3.Row, status: str, text: str = "", error: str | None = None) -> None:
    with transaction(conn):
        prev = conn.execute("SELECT attempts, mtime, size FROM file_text WHERE file_id = ?", (f["id"],)).fetchone()
        same_version = prev is not None and prev["mtime"] == f["mtime"] and prev["size"] == f["size"]
        attempts = (prev["attempts"] if same_version else 0) + (1 if status == "error" else 0)
        conn.execute("DELETE FROM file_fts WHERE rowid = ?", (f["id"],))
        if text:
            conn.execute("INSERT INTO file_fts (rowid, body) VALUES (?, ?)", (f["id"], text))
        conn.execute(
            """INSERT INTO file_text (file_id, size, mtime, status, attempts, error, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(file_id) DO UPDATE SET size = excluded.size, mtime = excluded.mtime,
                 status = excluded.status, attempts = excluded.attempts, error = excluded.error,
                 updated_at = excluded.updated_at""",
            (f["id"], f["size"], f["mtime"], status, attempts, error, now()),
        )


def read_one(conn: sqlite3.Connection, f: sqlite3.Row, client: SeafileClient) -> None:
    """Download, extract and store one document. Seafile errors propagate to the caller."""
    link = client.file_download_link(f["repo_id"], f["path"])
    with tempfile.TemporaryDirectory(prefix="memories-doc-") as td:
        local = Path(td) / f"file.{f['ext']}"
        client.download(link, local)
        try:
            text = extract(local, f["ext"])
        except Exception as e:  # a broken or odd file: remember it, retry later a few times
            log.info("no text from file %s: %s", f["id"], type(e).__name__)
            store(conn, f, "error", error=f"{type(e).__name__}: {e}"[:300])
            return
    store(conn, f, "done" if text else "skipped", text)
