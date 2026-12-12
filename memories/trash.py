"""The apps' recycle bin: /.orangedrive-trash/<epoch ms>~<url-encoded folder>/<item>.

Deleting in the apps moves an item into that hidden folder at the root of its library;
the apps delete it for good after 30 days. The service never indexes anything inside
it, so a trashed photo leaves the timeline, albums, tags, places, search and file counts,
and comes back with its people and tags when it is moved back.

Optionally (TRASH_PURGE_DAYS > 0) the nightly job also deletes expired bin folders.
That is the only place the service writes to Seafile, so it is off by default.
"""

from __future__ import annotations

import logging
import time

from .seafile import SeafileClient, SeafileError

log = logging.getLogger(__name__)

TRASH_ROOT = "/.orangedrive-trash"


def in_trash(path: str) -> bool:
    return path == TRASH_ROOT or path.startswith(TRASH_ROOT + "/")


def folder_time(name: str) -> float | None:
    """Seconds since the epoch from a bin folder name '<epoch ms>~<folder>', or None."""
    stamp, sep, _ = name.partition("~")
    if not sep or not stamp.isdigit():
        return None
    return int(stamp) / 1000


def purge_repo(client: SeafileClient, repo_id: str, days: int, now: float | None = None) -> list[str]:
    """Delete this library's bin folders older than `days`. Returns the folders deleted."""
    try:
        entries = client.list_dir(repo_id, TRASH_ROOT)
    except SeafileError:  # no bin in this library (404), or no permission
        return []
    cutoff = (now if now is not None else time.time()) - days * 86400
    deleted = []
    for e in entries:
        if e.get("type") != "dir":
            continue
        t = folder_time(e.get("name", ""))
        if t is None or t >= cutoff:  # not one of the apps' folders, or not expired
            continue
        path = f"{TRASH_ROOT}/{e['name']}"
        try:
            client.delete_dir(repo_id, path)
            deleted.append(path)
        except SeafileError as err:  # read-only library: the apps clean it up instead
            log.info("could not purge %s in library %s: %s", path, repo_id, err)
    return deleted
