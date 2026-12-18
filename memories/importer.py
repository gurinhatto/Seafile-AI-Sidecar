"""OneDrive import, run from the admin console.

rclone copies one batch (at most BATCH, 100 GB by default) from OneDrive to the staging folder
(IMPORT_DIR, on the big disk) and checks every file against OneDrive's QuickXorHash. The
import then uploads the batch into the admin's own Seafile library with the Seafile API,
giving each file its OneDrive modified date, reads the library back to confirm the size and
date of every file, deletes the staging copy, asks for a scan and waits until the photo service
has indexed the batch. Then the next batch. Nothing is ever deleted from OneDrive.

The worker starts `python -m memories import <run id>` as a separate low-priority process;
everything it does is in the database (import_runs, import_batches, import_files), so it can
be paused, resumed, cancelled and restarted at any point without copying anything twice.

The OneDrive login is the token `rclone authorize "onedrive"` prints, pasted on the admin
page. The rclone config holding it is kept encrypted (MEMORIES_SECRET_KEY) in the database
and written to a private temporary file only while rclone runs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent import futures
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

import httpx

from . import crypto
from .config import Settings, get_settings
from .db import connect, kv_get, kv_history, kv_push, kv_set, now
from .indexer.metadata import media_kind
from .logs import duration, n
from .seafile import SeafileAuthError, SeafileClient, SeafileError, SeafileUnavailable

log = logging.getLogger("memories.import")

REMOTE = "onedrive"
KV_CONFIG = "onedrive_rclone"        # Fernet-encrypted rclone config
KV_ACCOUNT = "onedrive_account"      # JSON: who is connected (no secrets)
GRAPH = "https://graph.microsoft.com/v1.0"
ACTIVE = ("planning", "running", "paused")
LOG_KEEP = 300
GB = 1024 ** 3
DATE_SLACK = 2                       # seconds: OneDrive keeps milliseconds, Seafile seconds
LINK_FILES = 300                     # files per upload link (links expire)
JUNK = {"desktop.ini", "thumbs.db", ".ds_store"}
# OneDrive keeps the Personal Vault locked to apps: listing it fails with
# "invalidResourceId: ObjectHandle is Invalid" (rclone issue #8736). Never listed or copied.
# OneDrive names the Personal Vault in the account's language; it is locked to apps in every one.
VAULTS = ("Personal Vault", "Cofre Pessoal", "Almacén personal", "Coffre-fort personnel", "Persönlicher Tresor",
          "Cassaforte personale", "Persoonlijke kluis")

# Tests swap this for an httpx.MockTransport (the Microsoft Graph check).
_graph_transport: httpx.BaseTransport | None = None


class Problem(Exception):
    """Something the admin has to see (shown as is)."""


class Paused(Exception):
    pass


class Cancelled(Exception):
    pass


def human(b: float | None) -> str:
    if b is None:
        return "–"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or unit == "TB":
            return f"{int(b)} B" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024
    return str(b)


# -- the OneDrive login ------------------------------------------------------------------------


def parse_token(text: str) -> dict[str, Any]:
    """The JSON from `rclone authorize "onedrive"`: alone, or inside everything it printed."""
    for m in re.finditer(r"\{.*?\}(?=\s*(?:<---|$))", text.strip(), re.S):
        try:
            token = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(token, dict) and token.get("access_token") and token.get("refresh_token"):
            return token
    try:
        token = json.loads(text.strip())
        if token.get("access_token") and token.get("refresh_token"):
            return token
    except (ValueError, AttributeError):
        pass
    raise Problem('Paste what `rclone authorize "onedrive"` printed between the arrows: '
                  'a line starting with {"access_token":')


def connect_onedrive(conn, text: str) -> dict[str, Any]:
    """Check the token with Microsoft, find the drive, and keep the rclone config encrypted."""
    token = parse_token(text)
    try:
        with httpx.Client(timeout=20, transport=_graph_transport) as c:
            r = c.get(f"{GRAPH}/me/drive", headers={"Authorization": f"Bearer {token['access_token']}"})
    except httpx.HTTPError as e:
        raise Problem(f"Microsoft could not be reached ({type(e).__name__}); try again") from None
    if r.status_code == 401:
        raise Problem("Microsoft refused this login: it is older than an hour or was revoked. "
                      'Run rclone authorize "onedrive" again and paste the new result.')
    if r.status_code != 200:
        raise Problem(f"Microsoft answered {r.status_code} when asked for the drive")
    drive = r.json()
    owner = (drive.get("owner") or {}).get("user") or {}
    quota = drive.get("quota") or {}
    config = (f"[{REMOTE}]\ntype = onedrive\ntoken = {json.dumps(token, separators=(',', ':'))}\n"
              f"drive_id = {drive['id']}\ndrive_type = {drive.get('driveType', 'personal')}\n")
    account = {"name": owner.get("displayName") or "", "email": owner.get("email") or "",
               "drive_type": drive.get("driveType", "personal"), "used": quota.get("used"),
               "total": quota.get("total"), "connected_at": now()}
    _store_config(conn, config)
    kv_set(conn, KV_ACCOUNT, json.dumps(account))
    log.info("OneDrive connected (%s drive%s)", account["drive_type"], f" of {account['name']}" if account["name"] else "")
    return account


def disconnect_onedrive(conn) -> None:
    if active_run(conn) and active_run(conn)["status"] != "paused":
        raise Problem("an import is running: pause or cancel it first")
    conn.execute("DELETE FROM kv WHERE key IN (?, ?)", (KV_CONFIG, KV_ACCOUNT))
    log.info("OneDrive disconnected")


def account(conn) -> dict[str, Any] | None:
    raw = kv_get(conn, KV_ACCOUNT)
    return json.loads(raw) if raw and kv_get(conn, KV_CONFIG) else None


def _store_config(conn, text: str) -> None:
    kv_set(conn, KV_CONFIG, crypto.encrypt_token(text).decode())


@contextmanager
def rclone_config(conn) -> Iterator[Path]:
    """The rclone config in a private temporary file while rclone runs. rclone renews the
    OneDrive token in it; the renewed config goes back into the database, encrypted."""
    blob = kv_get(conn, KV_CONFIG)
    text = crypto.decrypt_token(blob.encode()) if blob else None
    if not text:
        raise Problem("OneDrive is not connected (or MEMORIES_SECRET_KEY changed): connect it again")
    folder = Path(tempfile.mkdtemp(prefix="od-"))
    path = folder / "rclone.conf"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        yield path
    finally:
        try:
            renewed = path.read_text()
            if renewed.strip() and renewed != text and f"[{REMOTE}]" in renewed:
                _store_config(conn, renewed)
        except OSError:
            pass
        shutil.rmtree(folder, ignore_errors=True)


def remote(source: str) -> str:
    return f"{REMOTE}:{source.strip('/')}"


def rclone_run(settings: Settings, cfg: Path, *args: str, timeout: float = 120) -> str:
    try:
        r = subprocess.run([settings.rclone_bin, "--config", str(cfg), *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise Problem("rclone is not installed in this container (rebuild the image)") from None
    except subprocess.TimeoutExpired:
        raise Problem(f"OneDrive did not answer within {int(timeout)} s") from None
    if r.returncode != 0:
        raise Problem(f"rclone {args[0]}: {_rclone_error(r.stderr)}")
    return r.stdout


_FAILED_DIR = re.compile(r"ERROR : (.*?): (?:error listing|failed to open directory|couldn't list|error reading)")


def failed_folders(stderr: str) -> list[str]:
    """The folders rclone could not list, from its 'ERROR : <folder>: ...' lines ('' = the top)."""
    out: list[str] = []
    for ln in (stderr or "").splitlines():
        m = _FAILED_DIR.search(ln)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def _rclone_error(stderr: str) -> str:
    lines = [ln for ln in (stderr or "").strip().splitlines() if ln.strip()]
    errors = [ln for ln in lines if " ERROR " in ln]
    if errors:                       # the reason, not the summary line
        return errors[-1].split(" ERROR : ", 1)[-1][-400:]
    for ln in reversed(lines):
        try:
            return str(json.loads(ln).get("msg", ln))[:400]
        except ValueError:
            if "ERROR" in ln or "Failed" in ln:
                return ln[-400:]
    return (lines[-1] if lines else "failed")[-400:]


def folders(conn, path: str) -> list[dict[str, Any]]:
    """Sub-folders of a OneDrive folder, for the folder picker."""
    settings = get_settings()
    with rclone_config(conn) as cfg:
        out = rclone_run(settings, cfg, "lsjson", "--dirs-only", "--no-modtime", "--no-mimetype", remote(path), timeout=60)
    return sorted(({"name": d["Name"], "path": f"{path.strip('/')}/{d['Name']}".strip("/")} for d in json.loads(out)
                   if not (d["Name"] in VAULTS and not path.strip("/"))), key=lambda d: d["name"].lower())


# -- runs: what the admin page reads and changes -------------------------------------------------


def active_run(conn):
    return conn.execute(f"SELECT * FROM import_runs WHERE status IN ({','.join('?' * len(ACTIVE))}) "
                        "ORDER BY id DESC LIMIT 1", ACTIVE).fetchone()


def _seafile_for(conn, user_id: int) -> SeafileClient:
    row = conn.execute("SELECT token_enc, needs_login FROM users WHERE id = ?", (user_id,)).fetchone()
    token = crypto.decrypt_token(row["token_enc"]) if row and row["token_enc"] else None
    if not token or row["needs_login"]:
        raise Problem("your Seafile login is no longer stored: sign in to an app or this console again")
    return SeafileClient(token)


def libraries(conn, user_id: int) -> list[dict[str, Any]]:
    with _seafile_for(conn, user_id) as sf:
        return [{"id": r["id"], "name": r["name"], "encrypted": bool(r.get("encrypted"))}
                for r in sf.list_repos()]


def create_run(conn, admin_id: int, source: str, repo_id: str | None, new_library: str | None, target: str,
               batch_gb: float, only_media: bool, wait_index: bool, bwlimit_mb: int) -> int:
    if account(conn) is None:
        raise Problem("connect OneDrive first")
    if active_run(conn):
        raise Problem("another import is not finished: let it finish, or cancel it")
    if not 1 <= batch_gb <= 2000:
        raise Problem("batch size must be between 1 and 2000 GB")
    with _seafile_for(conn, admin_id) as sf:
        repos = {r["id"]: r for r in sf.list_repos()}
        if new_library:
            name = new_library.strip()
            same = [r for r in repos.values() if r["name"] == name]
            repo_id = same[0]["id"] if same else sf.create_repo(name)
        if not repo_id or repo_id not in repos and not new_library:
            raise Problem("choose one of your libraries")
        repo = repos.get(repo_id) or {"name": new_library.strip(), "encrypted": False}
    if repo.get("encrypted"):
        raise Problem("that library is encrypted: the photo service cannot read it; choose another")
    target = "/" + "/".join(p for p in target.replace("\\", "/").split("/") if p and p not in (".", ".."))
    t = now()
    rid = conn.execute(
        """INSERT INTO import_runs (user_id, source, repo_id, repo_name, target, batch_bytes, only_media, wait_index,
                                    bwlimit_mb, status, want, step, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planning', 'run', 'waiting for the worker to start it', ?, ?)""",
        (admin_id, source.strip("/"), repo_id, repo["name"], target, int(batch_gb * GB), int(only_media),
         int(wait_index), max(0, int(bwlimit_mb)), t, t)).lastrowid
    log.info("admin (user %s): OneDrive import %s asked: %s -> %s%s", admin_id, rid, source or "all of OneDrive",
             repo["name"], target)
    return rid


ACTIONS = ("pause", "resume", "cancel", "pause_after_batch", "keep_going", "allow_new_dates", "retry_failed", "skip_failed",
           "skip_unreadable")


def run_action(conn, run_id: int, action: str, admin_id: int) -> None:
    r = conn.execute("SELECT * FROM import_runs WHERE id = ?", (run_id,)).fetchone()
    if r is None:
        raise Problem("no such import")
    if r["status"] not in ACTIVE:
        raise Problem(f"this import is {r['status']}")
    t = now()
    if action == "pause":
        conn.execute("UPDATE import_runs SET want = 'pause', updated_at = ? WHERE id = ?", (t, run_id))
    elif action in ("resume", "allow_new_dates"):
        extra = ", allow_new_dates = 1" if action == "allow_new_dates" else ""
        conn.execute(f"UPDATE import_runs SET want = 'run', error = NULL{extra}, step = 'starting again', updated_at = ? "
                     "WHERE id = ?", (t, run_id))
    elif action == "cancel":
        conn.execute("UPDATE import_runs SET want = 'cancel', updated_at = ? WHERE id = ?", (t, run_id))
    elif action == "skip_unreadable":
        bad = json.loads(r["unreadable"] or "[]")
        if not bad:
            raise Problem("no unreadable folders to leave out")
        skip = sorted(set(json.loads(r["skip_folders"] or "[]")) | set(bad))
        conn.execute("UPDATE import_runs SET skip_folders = ?, unreadable = '[]', want = 'run', error = NULL, "
                     "step = 'listing again without those folders', updated_at = ? WHERE id = ?", (json.dumps(skip), t, run_id))
    elif action == "pause_after_batch":
        conn.execute("UPDATE import_runs SET pause_after_batch = 1, updated_at = ? WHERE id = ?", (t, run_id))
    elif action == "keep_going":
        conn.execute("UPDATE import_runs SET pause_after_batch = 0, updated_at = ? WHERE id = ?", (t, run_id))
    elif action in ("retry_failed", "skip_failed"):
        new = "pending" if action == "retry_failed" else "skipped"
        k = conn.execute(f"UPDATE import_files SET status = '{new}', error = NULL WHERE run_id = ? AND status = 'error'",
                         (run_id,)).rowcount
        conn.execute("UPDATE import_batches SET status = 'uploading', error = NULL WHERE run_id = ? AND status = 'error'",
                     (run_id,))
        conn.execute("UPDATE import_runs SET want = 'run', error = NULL, step = 'starting again', updated_at = ? WHERE id = ?",
                     (t, run_id))
        log.info("admin (user %s): import %s: %s %d failed files", admin_id, run_id,
                 "retrying" if new == "pending" else "skipping", k)
        return
    else:
        raise Problem(f"unknown action {action}")
    log.info("admin (user %s): import %s: %s", admin_id, run_id, action)


def _run_dict(r) -> dict[str, Any]:
    d = dict(r)
    d["progress"] = json.loads(r["progress"]) if r["progress"] else None
    d["unreadable"] = json.loads(r["unreadable"] or "[]")
    d["skip_folders"] = json.loads(r["skip_folders"] or "[]")
    for k in ("only_media", "wait_index", "allow_new_dates", "pause_after_batch"):
        d[k] = bool(d[k])
    return d


def runs(conn, limit: int = 20) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM import_runs ORDER BY id DESC LIMIT ?", (limit,)):
        d = _run_dict(r)
        d["done_bytes"] = conn.execute("SELECT COALESCE(SUM(bytes), 0) FROM import_batches WHERE run_id = ? AND status = 'done'",
                                       (r["id"],)).fetchone()[0]
        out.append(d)
    return out


def run_detail(conn, run_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM import_runs WHERE id = ?", (run_id,)).fetchone()
    if r is None:
        raise Problem("no such import")
    d = _run_dict(r)
    d["batches"] = [dict(b) for b in conn.execute("SELECT * FROM import_batches WHERE run_id = ? ORDER BY n", (run_id,))]
    d["done_bytes"] = sum(b["bytes"] for b in d["batches"] if b["status"] == "done")
    d["counts"] = {row[0]: row[1] for row in conn.execute(
        "SELECT status, COUNT(*) FROM import_files WHERE run_id = ? GROUP BY status", (run_id,))}
    d["failed"] = [dict(f) for f in conn.execute(
        "SELECT batch, path, size, error FROM import_files WHERE run_id = ? AND status = 'error' ORDER BY batch, path LIMIT 100",
        (run_id,))]
    d["log"] = kv_history(conn, f"import_log:{run_id}")[::-1][:150]
    return d


def staging_disk(settings: Settings) -> dict[str, Any] | None:
    try:
        u = shutil.disk_usage(settings.import_dir)
    except OSError:
        return None
    return {"path": str(settings.import_dir), "free": u.free, "total": u.total, "used_percent": round(100 * u.used / u.total, 1),
            "same_disk": settings.import_same_disk, "reserve": int(settings.import_reserve_gb * GB)}


# -- the import process --------------------------------------------------------------------------


class _Sender:
    """Sends one file; called from the upload threads. Each thread keeps its own upload link
    (renewed every LINK_FILES files) and touches neither the database nor the run."""

    def __init__(self, sf: SeafileClient, repo_id: str):
        self.sf, self.repo_id, self.local = sf, repo_id, threading.local()

    def __call__(self, job) -> dict[str, Any]:
        f, _, folder, local, _ = job
        tl = self.local
        for attempt in range(3):
            try:
                if getattr(tl, "link", None) is None or tl.used >= LINK_FILES:
                    tl.link, tl.used = self.sf.upload_link(self.repo_id), 0
                got = self.sf.upload_file(tl.link, local, folder, f["mtime"])
                tl.used += 1
                return got
            except SeafileError as e:
                if isinstance(e, SeafileAuthError) or (isinstance(e, SeafileUnavailable) and attempt == 2):
                    raise
                tl.link = None
                if attempt == 2:
                    return {"error": str(e)}
                time.sleep(5 * (attempt + 1))
        return {"error": "not sent"}


class Importer:
    def __init__(self, run_id: int) -> None:
        self.settings = get_settings()
        self.conn = connect()
        self.id = run_id
        self.base = self.settings.import_dir / f"run-{run_id}"
        self.staging = self.base / "staging"
        self.proc: subprocess.Popen | None = None
        self.cfg: Path | None = None

    # -- state -----------------------------------------------------------------

    def run_row(self):
        return self.conn.execute("SELECT * FROM import_runs WHERE id = ?", (self.id,)).fetchone()

    def set(self, **cols) -> None:
        cols["updated_at"] = now()
        names = ", ".join(f"{k} = ?" for k in cols)
        self.conn.execute(f"UPDATE import_runs SET {names} WHERE id = ?", (*cols.values(), self.id))

    def note(self, msg: str, level: int = logging.INFO, step: bool = True) -> None:
        log.log(level, "import %s: %s", self.id, msg)
        kv_push(self.conn, f"import_log:{self.id}",
                {"at": now(), "msg": msg, "level": logging.getLevelName(level).lower()}, keep=LOG_KEEP)
        if step:
            self.set(step=msg)

    def progress(self, **p) -> None:
        self.set(progress=json.dumps(p))

    def check(self) -> None:
        """Between steps and files: did the admin ask to pause or cancel?"""
        want = self.conn.execute("SELECT want FROM import_runs WHERE id = ?", (self.id,)).fetchone()["want"]
        if want == "pause":
            raise Paused()
        if want == "cancel":
            raise Cancelled()

    def batch(self, n_: int):
        return self.conn.execute("SELECT * FROM import_batches WHERE run_id = ? AND n = ?", (self.id, n_)).fetchone()

    def set_batch(self, n_: int, **cols) -> None:
        names = ", ".join(f"{k} = ?" for k in cols)
        self.conn.execute(f"UPDATE import_batches SET {names} WHERE run_id = ? AND n = ?", (*cols.values(), self.id, n_))

    # -- main ------------------------------------------------------------------

    def main(self) -> int:
        r = self.run_row()
        if r is None or r["status"] not in ACTIVE:
            return 0
        try:
            if r["want"] == "cancel":
                raise Cancelled()
            if r["want"] == "pause":
                raise Paused()
            with rclone_config(self.conn) as cfg:
                self.cfg = cfg
                self.set(status="running", error=None)
                if r["status"] == "planning" or not self.conn.execute(
                        "SELECT 1 FROM import_batches WHERE run_id = ? LIMIT 1", (self.id,)).fetchone():
                    self.plan()
                while True:
                    self.check()
                    b = self.conn.execute("SELECT * FROM import_batches WHERE run_id = ? AND status != 'done' ORDER BY n LIMIT 1",
                                          (self.id,)).fetchone()
                    if b is None:
                        break
                    self.do_batch(b["n"])
                    r = self.run_row()
                    if r["pause_after_batch"] and self.conn.execute(
                            "SELECT 1 FROM import_batches WHERE run_id = ? AND status != 'done'", (self.id,)).fetchone():
                        self.set(want="pause", pause_after_batch=0)
                        raise Paused()
            shutil.rmtree(self.base, ignore_errors=True)
            self.set(status="done", finished_at=now(), progress=None)
            self.note("all batches done: everything is in Seafile")
            return 0
        except Paused:
            self.stop_rclone()
            r = self.run_row()
            self.set(status="paused", want="pause", progress=None)
            self.note(f"paused{': ' + r['error'] if r['error'] else ''}")
            return 0
        except Cancelled:
            self.stop_rclone()
            shutil.rmtree(self.base, ignore_errors=True)
            self.set(status="cancelled", finished_at=now(), progress=None)
            self.note("cancelled: the staging copy is deleted; files already in Seafile stay there")
            return 0
        except Problem as e:
            self.stop_rclone()
            self.set(status="paused", want="pause", error=str(e), progress=None)
            self.note(f"stopped: {e}", logging.WARNING)
            return 1
        except SeafileUnavailable:
            self.stop_rclone()
            self.set(status="paused", want="pause", error="Seafile did not answer; resume when it is back", progress=None)
            self.note("stopped: Seafile did not answer", logging.WARNING)
            return 1
        except SeafileAuthError:
            self.stop_rclone()
            self.set(status="paused", want="pause", progress=None,
                     error="Seafile refused your stored login: sign in to the console again, then resume")
            self.note("stopped: Seafile refused the stored login", logging.WARNING)
            return 1
        except Exception as e:
            self.stop_rclone()
            log.exception("import %s failed", self.id)
            self.set(status="paused", want="pause", error=f"{type(e).__name__}: {e}"[:500], progress=None)
            self.note(f"stopped by an unexpected error: {type(e).__name__}: {e}", logging.ERROR)
            return 1

    # -- planning ---------------------------------------------------------------

    def plan(self) -> None:
        r = self.run_row()
        self.note(f"listing {'OneDrive/' + r['source'] if r['source'] else 'all of OneDrive'} (a few minutes for a large drive)")
        if r["source"].split("/")[0] in VAULTS:
            raise Problem("OneDrive's Personal Vault cannot be read by apps: move its files to a normal folder first")
        skip = json.loads(r["skip_folders"] or "[]")
        excludes = [x for f in (list(VAULTS) if not r["source"] else []) + skip for x in ("--exclude", f"/{_glob_escape(f)}/**")]
        try:
            lr = subprocess.run([self.settings.rclone_bin, "--config", str(self.cfg), "lsjson", "-R", "--files-only", "--hash",
                                 "--hash-type", "quickxor", "--no-mimetype", *excludes, remote(r["source"])],
                                capture_output=True, text=True, timeout=3 * 3600)
        except FileNotFoundError:
            raise Problem("rclone is not installed in this container (rebuild the image)") from None
        except subprocess.TimeoutExpired:
            raise Problem("listing OneDrive took over 3 hours") from None
        if lr.returncode != 0:
            bad = failed_folders(lr.stderr)
            if not bad or "" in bad:
                raise Problem(f"OneDrive could not be listed: {_rclone_error(lr.stderr)}")
            self.set(unreadable=json.dumps(bad))
            for f in bad:
                self.note(f"OneDrive refused to list the folder {f!r}", logging.WARNING, step=False)
            raise Problem(
                f"OneDrive would not let rclone read {len(bad)} folder{'s' if len(bad) != 1 else ''}: "
                + ", ".join(f"“{f}”" for f in bad[:10]) + (" and more" if len(bad) > 10 else "")
                + ". These are often shortcuts to folders someone shared with you that were since removed or "
                  "unshared. Choose 'Leave these folders out' to go on without them, or fix them in OneDrive and resume")
        self.set(unreadable="[]")
        out = lr.stdout
        if not r["source"]:
            self.note("the Personal Vault is left out (OneDrive keeps it locked to apps)", step=False)
        for f in skip:
            self.note(f"left out as asked: {f}", step=False)
        files = []
        for f in json.loads(out):
            if f["Name"].lower() in JUNK or f["Name"].startswith("~$"):
                continue
            if r["only_media"] and not media_kind(f["Path"]):
                continue
            files.append((f["Path"], int(f["Size"]), _epoch(f["ModTime"]), (f.get("Hashes") or {}).get("quickxor")))
        files.sort(key=lambda f: f[0].lower())          # folders stay together
        batches: list[list[tuple]] = []
        size = 0
        for f in files:
            if not batches or (size + f[1] > r["batch_bytes"] and batches[-1]):
                batches.append([])
                size = 0
            batches[-1].append(f)
            size += f[1]
        self.conn.execute("DELETE FROM import_files WHERE run_id = ?", (self.id,))
        self.conn.execute("DELETE FROM import_batches WHERE run_id = ?", (self.id,))
        self.conn.execute("BEGIN")
        for k, fs in enumerate(batches, 1):
            self.conn.execute("INSERT INTO import_batches (run_id, n, files, bytes) VALUES (?, ?, ?, ?)",
                              (self.id, k, len(fs), sum(f[1] for f in fs)))
            self.conn.executemany("INSERT INTO import_files (run_id, batch, path, size, mtime, hash) VALUES (?, ?, ?, ?, ?, ?)",
                                  [(self.id, k, *f) for f in fs])
        self.conn.execute("COMMIT")
        total = sum(f[1] for f in files)
        self.set(files=len(files), bytes=total, status="running")
        self.note(f"{n(len(files))} files, {human(total)}, in {len(batches)} batch{'es' if len(batches) != 1 else ''} "
                  f"of at most {human(r['batch_bytes'])}")

    # -- one batch --------------------------------------------------------------------

    def do_batch(self, k: int) -> None:
        b = self.batch(k)
        if b["status"] in ("planned", "downloading"):
            self.set_batch(k, status="downloading", started_at=b["started_at"] or now(), error=None)
            self.download(k)
            self.set_batch(k, status="uploading")
        if self.batch(k)["status"] == "uploading":
            self.upload(k)
            shutil.rmtree(self.staging, ignore_errors=True)
            self.note(f"batch {k}: staging copy deleted", step=False)
            self.set_batch(k, status="indexing" if self.run_row()["wait_index"] else "done")
        if self.batch(k)["status"] == "indexing":
            self.wait_indexed(k)
            self.set_batch(k, status="done")
        self.set_batch(k, finished_at=now())
        self.progress()
        self.note(f"batch {k} done", step=False)

    def _files(self, k: int, status: str | None = None) -> list:
        sql = "SELECT * FROM import_files WHERE run_id = ? AND batch = ?"
        args: list = [self.id, k]
        if status:
            sql += " AND status = ?"
            args.append(status)
        return self.conn.execute(sql + " ORDER BY path", args).fetchall()

    def download(self, k: int) -> None:
        r, b = self.run_row(), self.batch(k)
        files = self._files(k)
        self.base.mkdir(parents=True, exist_ok=True)
        self.staging.mkdir(exist_ok=True)
        staged = sum(f["size"] for f in files if (self.staging / f["path"]).is_file()
                     and (self.staging / f["path"]).stat().st_size == f["size"])
        need = (b["bytes"] - staged) + (b["bytes"] if self.settings.import_same_disk else 0) + int(self.settings.import_reserve_gb * GB)
        free = shutil.disk_usage(self.settings.import_dir).free
        if free < need:
            raise Problem(f"batch {k} needs {human(need)} free on the staging disk "
                          f"({'the download and its copy in Seafile' if self.settings.import_same_disk else 'the download'} "
                          f"plus {self.settings.import_reserve_gb:g} GB to spare); there is {human(free)}")
        listing = self.base / f"batch-{k}.txt"
        listing.write_text("".join(f["path"] + "\n" for f in files))
        self.note(f"batch {k}: downloading {n(len(files))} files, {human(b['bytes'])}")
        args = ["copy", remote(r["source"]), str(self.staging), "--files-from-raw", str(listing),
                "--transfers", "4", "--checkers", "8", "--retries", "5", "--low-level-retries", "20",
                "--stats", "10s", "--stats-log-level", "NOTICE", "--use-json-log"]
        if r["bwlimit_mb"]:
            args += ["--bwlimit", f"{r['bwlimit_mb']}M"]
        started = time.monotonic()
        self.rclone_follow(args, lambda s: self.progress(step="download", bytes=s.get("bytes"), total=b["bytes"],
                                                         speed=s.get("speed"), eta=s.get("eta"), batch=k))
        self.note(f"batch {k}: downloaded in {duration(time.monotonic() - started)}; checking every file against OneDrive")
        self.check()
        self.rclone_follow(["check", remote(r["source"]), str(self.staging), "--files-from-raw", str(listing),
                            "--one-way", "--use-json-log"], None)
        for f in files:   # rclone sets the dates from OneDrive; Seafile gets them from these
            p = self.staging / f["path"]
            if not p.is_file() or p.stat().st_size != f["size"]:
                raise Problem(f"{f['path']} is missing or has the wrong size after the download")
            if abs(p.stat().st_mtime - f["mtime"]) > DATE_SLACK:
                os.utime(p, (f["mtime"], f["mtime"]))
        self.note(f"batch {k}: all {n(len(files))} files match OneDrive's checksums", step=False)

    def rclone_follow(self, args: list[str], on_stats) -> None:
        """Run rclone, reading its log for progress, and stop it if the admin pauses."""
        cmd = [self.settings.rclone_bin, "--config", str(self.cfg), *args]
        tail: list[str] = []
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        last_check = 0.0
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            try:
                entry = json.loads(line)
            except ValueError:
                entry = {"msg": line.strip()}
            if entry.get("stats") and on_stats:
                on_stats(entry["stats"])
            elif entry.get("level") in ("error", "critical") or "ERROR" in line:
                tail = (tail + [str(entry.get("msg", line)).strip()])[-5:]
            if time.monotonic() - last_check > 3:
                last_check = time.monotonic()
                self.check()
        rc = self.proc.wait()
        self.proc = None
        if rc != 0:
            raise Problem(f"rclone {args[0]} failed: {tail[-1] if tail else f'exit {rc}'}"
                          + (" (some files differ from OneDrive)" if args[0] == "check" else ""))

    def stop_rclone(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def upload(self, k: int) -> None:
        r = self.run_row()
        pending = self._files(k, "pending")
        total = len(self._files(k))
        streams = max(1, self.settings.import_uploads)
        self.note(f"batch {k}: uploading {n(len(pending))} files to {r['repo_name']}{r['target'] if r['target'] != '/' else ''}"
                  + (f", {streams} at a time" if streams > 1 else ""))
        by_folder: dict[str, list] = {}
        for f in pending:
            by_folder.setdefault(self._folder(r, f["path"]), []).append(f)
        self.done, self.sent = total - len(pending), 0
        started = time.monotonic()
        with _seafile_for(self.conn, r["user_id"]) as sf:
            # What to send: files already there (from before a restart) are settled first.
            jobs: list[tuple[Any, str, str, Path, bool]] = []      # file, name, folder, local copy, folder is new
            for folder, files in sorted(by_folder.items()):
                self.check()
                present = self._listing(sf, r["repo_id"], folder)
                new_folder = present is None
                for f in files:
                    name = PurePosixPath(f["path"]).name
                    have = (present or {}).get(name)
                    if have and have.get("size") == f["size"]:
                        self._file_ok(f)          # uploaded before a restart
                        self.done += 1
                        continue
                    if have:
                        self._file_error(f, "a different file of this name is already in the library")
                        continue
                    local = self.staging / f["path"]
                    if not local.is_file():
                        # The staging copy is gone (deleted by hand?): download the batch again.
                        self.set_batch(k, status="downloading")
                        raise Problem(f"{f['path']} is missing from the staging folder: resume to download batch {k} again")
                    jobs.append((f, name, folder, local, new_folder))
                    new_folder = False

            def settle(job, got) -> None:
                f, name, folder = job[0], job[1], job[2]
                if "error" in got:
                    self._file_error(f, f"upload failed: {got['error']}"[:300])
                elif got.get("name") != name:
                    self._file_error(f, f"Seafile stored it as {got.get('name')!r}: a file of that name appeared")
                else:
                    self._file_ok(f)
                    self.done += 1
                    self.sent += f["size"]
                    if self.done % 20 == 0:
                        self.set_batch(k, uploaded=self.done)
                        secs = max(1e-3, time.monotonic() - started)
                        self.progress(step="upload", files=self.done, total_files=total, speed=self.sent / secs, batch=k)

            send = _Sender(sf, r["repo_id"])
            # One at a time until Seafile has shown it keeps the dates.
            i = 0
            while i < len(jobs):
                self.check()
                job = jobs[i]
                i += 1
                got = send(job)
                settle(job, got)
                if "error" not in got and got.get("name") == job[1]:
                    self._check_dates(sf, r, job[2], [job[0]], first=True)
                    break
            # The rest in parallel. The first file into a new folder goes alone, so that two uploads
            # never create the same folder at once.
            inflight: dict[Any, tuple] = {}

            def collect(everything: bool = False) -> None:
                if not inflight:
                    return
                ready, _ = futures.wait(list(inflight), return_when=futures.ALL_COMPLETED if everything else futures.FIRST_COMPLETED)
                for fut in ready:
                    settle(inflight.pop(fut), fut.result())

            with futures.ThreadPoolExecutor(streams, thread_name_prefix="upload") as pool:
                try:
                    for job in jobs[i:]:
                        self.check()
                        if job[4]:
                            collect(everything=True)
                            settle(job, send(job))
                            continue
                        while len(inflight) >= streams:
                            collect()
                        inflight[pool.submit(send, job)] = job
                    while inflight:
                        collect()
                except BaseException:
                    # Pause, cancel or a Seafile outage: let the uploads under way finish and keep what got in.
                    for fut in list(inflight):
                        fut.cancel()
                    futures.wait(list(inflight))
                    for fut, job in list(inflight.items()):
                        if not fut.cancelled() and fut.exception() is None:
                            settle(job, fut.result())
                    raise
            done = self.done
            self.set_batch(k, uploaded=done)
            self.note(f"batch {k}: {n(done)} of {n(total)} files in Seafile; checking every size and date", step=False)
            for folder, files in sorted(by_folder.items()):
                self.check()
                self._check_dates(sf, r, folder, [f for f in files if self._status(f) == "uploaded"])
        failed = self.conn.execute("SELECT COUNT(*) FROM import_files WHERE run_id = ? AND batch = ? AND status = 'error'",
                                   (self.id, k)).fetchone()[0]
        if failed:
            self.set_batch(k, status="error", error=f"{failed} files failed")
            raise Problem(f"batch {k}: {failed} file{'s' if failed != 1 else ''} could not be uploaded (see the list). "
                          "Retry them or skip them; the staging copy is kept")

    def _folder(self, r, path: str) -> str:
        parent = str(PurePosixPath(path).parent)
        parts = [p for p in (r["target"].strip("/"), "" if parent == "." else parent) if p]
        return "/" + "/".join(parts) if parts else "/"

    def _listing(self, sf: SeafileClient, repo_id: str, folder: str) -> dict[str, dict] | None:
        try:
            items = sf.list_dir(repo_id, folder)
        except SeafileUnavailable:
            raise
        except SeafileError:
            return None          # the folder does not exist yet
        return {i["name"]: i for i in items if i.get("type", "file") == "file"}

    def _status(self, f) -> str:
        return self.conn.execute("SELECT status FROM import_files WHERE id = ?", (f["id"],)).fetchone()[0]

    def _file_ok(self, f) -> None:
        self.conn.execute("UPDATE import_files SET status = 'uploaded', error = NULL WHERE id = ?", (f["id"],))

    def _file_error(self, f, msg: str) -> None:
        self.conn.execute("UPDATE import_files SET status = 'error', error = ? WHERE id = ?", (msg, f["id"]))
        self.note(f"{f['path']}: {msg}", logging.WARNING, step=False)

    def _check_dates(self, sf: SeafileClient, r, folder: str, files: list, first: bool = False) -> None:
        if not files:
            return
        present = self._listing(sf, r["repo_id"], folder) or {}
        allow = bool(self.run_row()["allow_new_dates"])
        for f in files:
            name = PurePosixPath(f["path"]).name
            have = present.get(name)
            if not have:
                self._file_error(f, "not in the library after the upload")
            elif have.get("size") != f["size"]:
                self._file_error(f, f"Seafile has {have.get('size')} bytes, OneDrive {f['size']}")
            elif abs((have.get("mtime") or 0) - f["mtime"]) > DATE_SLACK and not allow:
                if first:
                    raise Problem(
                        "Seafile did not keep the file's date (it shows the upload time). Photos with a date inside "
                        "the file are not affected; files without one would show the upload day. Choose "
                        "'Go on without dates' to continue anyway, or cancel")
                self._file_error(f, "Seafile has another date than OneDrive")

    def wait_indexed(self, k: int) -> None:
        r = self.run_row()
        self.conn.execute("INSERT INTO crawl_requests (user_id, requested_at) VALUES (?, ?) "
                          "ON CONFLICT(user_id) DO UPDATE SET requested_at = excluded.requested_at", (r["user_id"], now()))
        self.note(f"batch {k}: waiting for the photo service to find and index the new files")
        while True:
            self.check()
            asked = self.conn.execute("SELECT 1 FROM crawl_requests WHERE user_id = ?", (r["user_id"],)).fetchone()
            new = self.conn.execute("SELECT COUNT(*) FROM media WHERE user_id = ? AND status = 'new'", (r["user_id"],)).fetchone()[0]
            if not asked and new == 0:
                ai = self.conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'pending'").fetchone()[0]
                self.note(f"batch {k}: indexed ({n(ai)} AI jobs go on in the background)", step=False)
                return
            self.progress(step="index", waiting=new, batch=k)
            for _ in range(15):
                time.sleep(2)
                self.check()


def _glob_escape(path: str) -> str:
    """A folder name as a literal in an rclone filter."""
    return re.sub(r"([\\*?\[\]{}])", r"\\\1", path)


def _epoch(iso: str) -> float:
    from datetime import datetime

    iso = re.sub(r"(\.\d{6})\d+", r"\1", iso.replace("Z", "+00:00"))
    return datetime.fromisoformat(iso).timestamp()


def main(run_id: int) -> int:
    imp = Importer(run_id)

    def _stop(*_):
        # The worker stops: leave the run as it is (it resumes when the worker starts again).
        imp.stop_rclone()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    return imp.main()


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1])))
