"""Library crawler: finds photos and videos and keeps media rows in sync.

- Lists libraries, skips encrypted ones (the service cannot read them).
- Re-walks a library only when its head commit changed.
- Compares size and mtime per file; changed files are re-indexed.
- Files that disappear become 'missing' (not deleted) so moves and renames keep
  their people, tags and story decisions when the file is seen again.
- The apps' recycle bin (/.orangedrive-trash/) is never indexed: a trashed photo goes
  missing, and moving it back restores it.
- When an original goes missing, its hidden exact copy becomes the visible photo.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field

from ..config import get_settings
from ..db import kv_get, kv_set, now, transaction
from ..files import drop_repo_files, sync_repo_files
from ..seafile import SeafileAuthError, SeafileClient
from ..trash import in_trash
from .metadata import media_kind

log = logging.getLogger(__name__)


@dataclass
class CrawlStats:
    repos_seen: int = 0
    repos_walked: int = 0
    repos_skipped_encrypted: int = 0
    added: int = 0
    changed: int = 0
    missing: int = 0
    returned: int = 0
    errors: list[str] = field(default_factory=list)


def repo_marker(repo: dict) -> str:
    # api2 returns head_commit_id on recent versions; fall back to mtime + size.
    head = repo.get("head_commit_id") or repo.get("head_cmmt_id")
    return head if head else f"mtime:{repo.get('mtime')}:size:{repo.get('size')}"


def crawl_user(conn: sqlite3.Connection, user_id: int, client: SeafileClient, force: bool = False) -> CrawlStats:
    stats = CrawlStats()
    repos = client.list_repos()
    seen_repo_ids: set[str] = set()
    known = {r["repo_id"]: r for r in conn.execute("SELECT * FROM repos WHERE user_id = ?", (user_id,))}
    # Walk every library once more when the crawl rules change (v1: files index, v2: recycle bin).
    files_key = f"crawl_v2:{user_id}"
    force = force or kv_get(conn, files_key) is None

    for repo in repos:
        rid = repo["id"]
        seen_repo_ids.add(rid)
        stats.repos_seen += 1
        encrypted = bool(repo.get("encrypted"))
        marker = repo_marker(repo)
        if encrypted:
            stats.repos_skipped_encrypted += 1
            conn.execute(
                """INSERT INTO repos (user_id, repo_id, name, encrypted, head_commit, last_crawl, kind, owner)
                   VALUES (?, ?, ?, 1, NULL, ?, ?, ?)
                   ON CONFLICT(user_id, repo_id) DO UPDATE SET name = excluded.name, encrypted = 1,
                     kind = excluded.kind, owner = excluded.owner""",
                (user_id, rid, repo.get("name"), now(), repo.get("type"), repo.get("owner")),
            )
            drop_repo_files(conn, user_id, rid)  # a library that became a vault leaves the index
            continue
        prev = known.get(rid)
        if prev and prev["head_commit"] == marker and not force:
            continue
        try:
            all_files = [f for f in client.list_files_recursive(rid) if not in_trash(f["path"])]
        except SeafileAuthError:
            raise
        except Exception as e:  # one broken library must not stop the others
            log.warning("crawl of library %s failed: %s", rid, e)
            stats.errors.append(f"{rid}: {e}")
            continue
        stats.repos_walked += 1
        with transaction(conn):
            _sync_repo(conn, user_id, rid, [f for f in all_files if media_kind(f["path"])], stats)
            sync_repo_files(conn, user_id, rid, all_files)
            conn.execute(
                """INSERT INTO repos (user_id, repo_id, name, encrypted, head_commit, last_crawl, kind, owner)
                   VALUES (?, ?, ?, 0, ?, ?, ?, ?)
                   ON CONFLICT(user_id, repo_id) DO UPDATE SET
                     name = excluded.name, encrypted = 0, kind = excluded.kind, owner = excluded.owner,
                     head_commit = excluded.head_commit, last_crawl = excluded.last_crawl""",
                (user_id, rid, repo.get("name"), marker, now(), repo.get("type"), repo.get("owner")),
            )

    # Libraries that vanished (deleted or unshared): their media go missing.
    gone = set(known) - seen_repo_ids
    for rid in gone:
        with transaction(conn):
            cur = conn.execute(
                "UPDATE media SET status = 'missing', missing_since = ? WHERE user_id = ? AND repo_id = ? AND status != 'missing'",
                (now(), user_id, rid),
            )
            stats.missing += cur.rowcount
            drop_repo_files(conn, user_id, rid)
            conn.execute("DELETE FROM repos WHERE user_id = ? AND repo_id = ?", (user_id, rid))
    if not stats.errors:
        kv_set(conn, files_key, str(now()))
    return stats


def _sync_repo(conn: sqlite3.Connection, user_id: int, repo_id: str, files: list[dict], stats: CrawlStats) -> None:
    existing = {
        r["path"]: r
        for r in conn.execute(
            "SELECT id, path, size, mtime, status, indexed_at, content_hash FROM media WHERE user_id = ? AND repo_id = ?",
            (user_id, repo_id),
        )
    }
    t = now()
    seen: set[str] = set()
    for f in files:
        path = f["path"]
        seen.add(path)
        size, mtime = f.get("size"), f.get("mtime")
        row = existing.get(path)
        if row is None:
            conn.execute(
                """INSERT INTO media (user_id, repo_id, path, kind, size, mtime, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'new')""",
                (user_id, repo_id, path, media_kind(path), size, mtime),
            )
            stats.added += 1
        elif row["size"] != size or row["mtime"] != mtime:
            conn.execute(
                """UPDATE media SET size = ?, mtime = ?, status = 'new', attempts = 0, error = NULL,
                   missing_since = NULL WHERE id = ?""",
                (size, mtime, row["id"]),
            )
            stats.changed += 1
        elif row["status"] == "missing":
            conn.execute(
                "UPDATE media SET status = ?, missing_since = NULL WHERE id = ?",
                ("indexed" if row["indexed_at"] else "new", row["id"]),
            )
            _hide_if_copy(conn, user_id, row)
            stats.returned += 1
    gone = []
    for path, row in existing.items():
        if path not in seen and row["status"] != "missing":
            conn.execute("UPDATE media SET status = 'missing', missing_since = ? WHERE id = ?", (t, row["id"]))
            gone.append(row["id"])
            stats.missing += 1
    _promote_copies(conn, gone)


def _promote_copies(conn: sqlite3.Connection, gone: list[int]) -> None:
    """An original went missing (deleted, trashed): its oldest visible copy takes its place."""
    from .process import enqueue_ai_jobs

    for mid in gone:
        copy = conn.execute(
            "SELECT id, mtime FROM media WHERE dup_of = ? AND status = 'indexed' ORDER BY id LIMIT 1", (mid,)
        ).fetchone()
        if copy is None:
            continue
        conn.execute("UPDATE media SET dup_of = NULL WHERE id = ?", (copy["id"],))
        conn.execute("UPDATE media SET dup_of = ? WHERE dup_of = ?", (copy["id"], mid))
        enqueue_ai_jobs(conn, copy["id"], copy["mtime"], get_settings())  # copies had no AI results


def _hide_if_copy(conn: sqlite3.Connection, user_id: int, row: sqlite3.Row) -> None:
    """A photo back from the bin whose copy took its place stays hidden as that copy's duplicate."""
    if not row["content_hash"]:
        return
    other = conn.execute(
        """SELECT MIN(id) AS id FROM media WHERE user_id = ? AND content_hash = ? AND id != ?
           AND status = 'indexed' AND dup_of IS NULL""",
        (user_id, row["content_hash"], row["id"]),
    ).fetchone()["id"]
    if other is not None:
        conn.execute("UPDATE media SET dup_of = ? WHERE id = ?", (other, row["id"]))


def purge_missing(conn: sqlite3.Connection, older_than_days: int = 30) -> int:
    """Delete rows that have been missing for a long time (nightly)."""
    cutoff = now() - older_than_days * 86400
    return conn.execute("DELETE FROM media WHERE status = 'missing' AND missing_since < ?", (cutoff,)).rowcount
