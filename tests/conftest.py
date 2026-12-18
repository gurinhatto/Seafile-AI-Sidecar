from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet
from PIL import Image


@dataclass
class FakeFile:
    data: bytes
    mtime: int


@dataclass
class FakeSeafile:
    """Just enough of the Seafile api2 for the service."""

    accounts: dict[str, dict] = field(default_factory=dict)      # username -> {password, email, otp}
    tokens: dict[str, str] = field(default_factory=dict)         # token -> email
    repos: dict[str, list[dict]] = field(default_factory=dict)   # email -> repo list
    files: dict[tuple[str, str], FakeFile] = field(default_factory=dict)  # (repo_id, path) -> file
    down: bool = False
    calls: list[str] = field(default_factory=list)
    keep_upload_dates: bool = True    # Seafile honours last_modify on uploads
    uploads: int = 0

    def add_user(self, username: str, password: str, email: str, otp: str | None = None) -> str:
        self.accounts[username] = {"password": password, "email": email, "otp": otp}
        token = f"tok-{email}"
        self.tokens[token] = email
        self.repos.setdefault(email, [])
        return token

    def add_repo(self, email: str, repo_id: str, name: str, encrypted: bool = False, head: str = "c1") -> None:
        self.repos[email].append({"id": repo_id, "name": name, "encrypted": encrypted, "head_commit_id": head, "type": "repo"})

    def set_head(self, repo_id: str, head: str) -> None:
        for repos in self.repos.values():
            for r in repos:
                if r["id"] == repo_id:
                    r["head_commit_id"] = head

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path
        self.calls.append(path)
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/api2/ping/":
            return httpx.Response(200, json="pong")
        if path == "/api2/auth-token/":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            acc = self.accounts.get(form.get("username", ""))
            if not acc or acc["password"] != form.get("password"):
                return httpx.Response(400, json={"non_field_errors": ["bad"]})
            if acc["otp"] and request.headers.get("X-SEAFILE-OTP") != acc["otp"]:
                return httpx.Response(400, json={"non_field_errors": ["otp"]}, headers={"X-Seafile-OTP": "required"})
            return httpx.Response(200, json={"token": f"tok-{acc['email']}"})
        if path.startswith("/seafhttp/upload-api/"):
            return self._upload(request, path[len("/seafhttp/upload-api/"):])
        if path.startswith("/seafhttp/files/"):
            repo_id, _, fpath = path[len("/seafhttp/files/"):].partition("/")
            f = self.files.get((repo_id, "/" + fpath))
            return httpx.Response(200, content=f.data) if f else httpx.Response(404)
        auth = request.headers.get("Authorization", "")
        email = self.tokens.get(auth.removeprefix("Token "))
        if not email:
            return httpx.Response(401, json={"detail": "Invalid token"})
        if path == "/api2/account/info/":
            return httpx.Response(200, json={"email": email, "name": email.split("@")[0]})
        if path == "/api2/repos/" and request.method == "POST":
            name = parse_qs(request.content.decode())["name"][0]
            rid = f"repo-{len(self.repos[email]) + 1}-{name}"
            self.add_repo(email, rid, name)
            return httpx.Response(200, json={"repo_id": rid, "repo_name": name})
        if path == "/api2/repos/":
            return httpx.Response(200, json=self.repos.get(email, []))
        if path.startswith("/api2/repos/"):
            repo_id = path.split("/")[3]
            if not any(r["id"] == repo_id for r in self.repos.get(email, [])):
                return httpx.Response(403, json={"error_msg": "Permission denied"})
            if path.endswith("/dir/"):
                if q.get("recursive") == "1":
                    out = []
                    for (rid, fp), f in self.files.items():
                        if rid == repo_id:
                            parent, _, name = fp.rpartition("/")
                            out.append({"type": "file", "name": name, "parent_dir": parent or "/",
                                        "size": len(f.data), "mtime": f.mtime, "id": "x"})
                    return httpx.Response(200, json=out)
                # One folder level: its files and sub-folders; 404 when the folder does not exist.
                base = q.get("p", "/").rstrip("/")
                under = [fp[len(base) + 1:] for (rid, fp) in self.files if rid == repo_id and fp.startswith(base + "/")]
                if not under:
                    return httpx.Response(404, json={"error_msg": "Folder not found"})
                if request.method == "DELETE":
                    for fp in [fp for (rid, fp) in self.files if rid == repo_id and fp.startswith(base + "/")]:
                        del self.files[(repo_id, fp)]
                    return httpx.Response(200, json="success")
                names = {u.split("/", 1)[0]: ("dir" if "/" in u else "file") for u in under}
                out = []
                for n, t in sorted(names.items()):
                    f = self.files.get((repo_id, f"{base}/{n}"))
                    out.append({"type": t, "name": n} | ({"size": len(f.data), "mtime": f.mtime} if t == "file" and f else {}))
                return httpx.Response(200, json=out)
            if path.endswith("/upload-link/"):
                return httpx.Response(200, content=json.dumps(f"http://seafile.test/seafhttp/upload-api/{repo_id}"))
            if path.endswith("/file/"):
                fp = q["p"]
                if (repo_id, fp) not in self.files:
                    return httpx.Response(404, json={"error_msg": "File not found"})
                return httpx.Response(200, content=json.dumps(f"http://seafile.test/seafhttp/files/{repo_id}{fp}"))
        return httpx.Response(404)


    def _upload(self, request: httpx.Request, repo_id: str) -> httpx.Response:
        """Seafile's upload-api: multipart with parent_dir, relative_path, replace, last_modify, file."""
        import re
        import time
        from datetime import datetime

        body = request.read()
        boundary = request.headers["content-type"].split("boundary=", 1)[1].strip('"').encode()
        fields, name, data = {}, None, b""
        for part in body.split(b"--" + boundary)[1:-1]:
            head, _, value = part.lstrip(b"\r\n").partition(b"\r\n\r\n")
            value = value[:-2] if value.endswith(b"\r\n") else value
            disp = head.decode("utf-8")
            key = re.search(r'name="([^"]*)"', disp).group(1)
            fname = re.search(r'filename="([^"]*)"', disp)
            if fname:
                name, data = fname.group(1), value
            else:
                fields[key] = value.decode("utf-8")
        folder = "/" + "/".join(p for p in (fields.get("parent_dir", "/").strip("/"), fields.get("relative_path", "").strip("/")) if p)
        path = f"{folder.rstrip('/')}/{name}"
        stem, dot, ext = name.rpartition(".")
        k = 1
        while (repo_id, path) in self.files and fields.get("replace") != "1":
            path = f"{folder.rstrip('/')}/{stem} ({k}).{ext}" if dot else f"{folder.rstrip('/')}/{name} ({k})"
            k += 1
        lm = fields.get("last_modify")
        mtime = (int(datetime.fromisoformat(lm.replace("Z", "+00:00")).timestamp()) if lm and self.keep_upload_dates
                 else int(time.time()))
        self.files[(repo_id, path)] = FakeFile(data, mtime)
        self.uploads += 1
        return httpx.Response(200, json=[{"name": path.rsplit("/", 1)[1], "id": "x", "size": len(data)}])


def jpeg_bytes(color=(200, 100, 50), size=(640, 480), noise_seed: int | None = None) -> bytes:
    img = Image.new("RGB", size, color)
    if noise_seed is not None:
        import numpy as np

        rng = np.random.default_rng(noise_seed)
        img = Image.fromarray(rng.integers(0, 255, (size[1], size[0], 3), dtype=np.uint8))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("MODELS_DIR", str(tmp_path / "models"))
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backup"))
    monkeypatch.setenv("SEAFILE_URL", "http://seafile.test")
    monkeypatch.setenv("MEMORIES_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DEFAULT_TZ", "Africa/Maputo")
    from memories import config, crypto
    from memories.auth import login_limiter, token_cache

    config.reset_settings()
    crypto.reset()
    token_cache.clear()
    login_limiter.clear()
    from memories.db import migrate

    migrate()
    yield tmp_path
    config.reset_settings()
    crypto.reset()


@pytest.fixture
def seafile(env):
    from memories import seafile as sf_mod

    fake = FakeSeafile()
    sf_mod.set_transport(httpx.MockTransport(fake.handler))
    yield fake
    sf_mod.set_transport(None)


@pytest.fixture
def conn(env):
    from memories.db import connect

    c = connect()
    yield c
    c.close()


@pytest.fixture
def client(seafile):
    from fastapi.testclient import TestClient

    from memories.api.app import create_app

    return TestClient(create_app())


@pytest.fixture
def fake_exiftool(monkeypatch):
    """exiftool is not needed for tests: metadata comes from this dict, keyed by file size."""
    meta_by_size: dict[int, dict] = {}

    def run(path):
        return meta_by_size.get(path.stat().st_size, {})

    from memories.indexer import metadata

    monkeypatch.setattr(metadata, "run_exiftool", run)
    return meta_by_size
