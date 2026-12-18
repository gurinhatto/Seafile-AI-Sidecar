"""Minimal Seafile Web API client (api2).

The service reads from Seafile; the only writes are the admin's OneDrive import (uploads
into the admin's own library) and the optional bin purge. Field names follow Seafile 9 to 12;
where they differ between versions the code falls back gracefully.
Tokens and passwords are never logged.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx

from .config import get_settings

log = logging.getLogger(__name__)

# httpx logs full URLs at INFO; download links embed one-time tokens.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class SeafileError(Exception):
    pass


class SeafileUnavailable(SeafileError):
    """Network error or 5xx: Seafile could not be reached."""


class SeafileAuthError(SeafileError):
    """The token was rejected (401)."""


class InvalidCredentials(SeafileError):
    pass


class OTPRequired(SeafileError):
    pass


class SeafileClient:
    def __init__(
        self,
        token: str | None = None,
        base_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        s = get_settings()
        self.base_url = (base_url or s.seafile_internal_url).rstrip("/")
        self.public_url = s.seafile_url
        self.token = token
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Token {token}"
        self._http = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=s.seafile_timeout,
            transport=transport or _default_transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "SeafileClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- low level -------------------------------------------------------

    def _request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        try:
            resp = self._http.request(method, url, **kw)
        except httpx.HTTPError as e:
            raise SeafileUnavailable(type(e).__name__) from None
        if resp.status_code == 401:
            raise SeafileAuthError("token rejected")
        if resp.status_code >= 500:
            raise SeafileUnavailable(f"HTTP {resp.status_code}")
        return resp

    def _json(self, method: str, url: str, **kw: Any) -> Any:
        resp = self._request(method, url, **kw)
        if resp.status_code >= 400:
            raise SeafileError(f"{method} {url.split('?')[0]} -> HTTP {resp.status_code}")
        return resp.json()

    # -- auth --------------------------------------------------------------

    def auth_token(self, username: str, password: str, otp: str | None = None) -> str:
        headers = {"X-SEAFILE-OTP": otp} if otp else {}
        try:
            resp = self._http.post(
                "/api2/auth-token/",
                data={"username": username, "password": password},
                headers=headers,
            )
        except httpx.HTTPError as e:
            raise SeafileUnavailable(type(e).__name__) from None
        if resp.status_code >= 500:
            raise SeafileUnavailable(f"HTTP {resp.status_code}")
        if resp.headers.get("X-Seafile-OTP", "").lower() == "required":
            raise OTPRequired("two-factor code required")
        if resp.status_code != 200:
            raise InvalidCredentials("invalid username, password or code")
        token = resp.json().get("token")
        if not token:
            raise InvalidCredentials("no token returned")
        return token

    def account_info(self) -> dict[str, Any]:
        return self._json("GET", "/api2/account/info/")

    def server_info(self) -> dict[str, Any]:
        return self._json("GET", "/api2/server-info/")

    def ping(self) -> bool:
        try:
            return self._request("GET", "/api2/ping/").status_code == 200
        except SeafileError:
            return False

    # -- libraries and files ------------------------------------------------

    def list_repos(self) -> list[dict[str, Any]]:
        repos = self._json("GET", "/api2/repos/")
        seen: dict[str, dict[str, Any]] = {}
        for r in repos:
            rid = r.get("id")
            if rid and rid not in seen:  # a library can be listed as owned, shared and group
                seen[rid] = r
        return list(seen.values())

    def list_dir(self, repo_id: str, path: str) -> list[dict[str, Any]]:
        return self._json("GET", f"/api2/repos/{repo_id}/dir/", params={"p": path})

    def delete_dir(self, repo_id: str, path: str) -> None:
        """Delete a folder (used only by the optional bin purge)."""
        resp = self._request("DELETE", f"/api2/repos/{repo_id}/dir/", params={"p": path})
        if resp.status_code >= 400:
            raise SeafileError(f"delete failed: HTTP {resp.status_code}")

    def list_files_recursive(self, repo_id: str) -> Iterator[dict[str, Any]]:
        """Yield every file as {path, size, mtime}.

        Uses one recursive listing when the server supports it, else walks
        directory by directory.
        """
        try:
            entries = self._json(
                "GET", f"/api2/repos/{repo_id}/dir/", params={"p": "/", "t": "f", "recursive": "1"}
            )
        except SeafileAuthError:
            raise
        except SeafileError:
            entries = None
        if isinstance(entries, list) and (not entries or "parent_dir" in entries[0]):
            for e in entries:
                if e.get("type", "file") != "file":
                    continue
                parent = e.get("parent_dir") or "/"
                yield {
                    "path": _join(parent, e["name"]),
                    "size": e.get("size"),
                    "mtime": e.get("mtime"),
                }
            return
        stack = ["/"]
        while stack:
            d = stack.pop()
            for e in self.list_dir(repo_id, d):
                p = _join(d, e["name"])
                if e.get("type") == "dir":
                    stack.append(p)
                elif e.get("type") == "file":
                    yield {"path": p, "size": e.get("size"), "mtime": e.get("mtime")}

    def file_download_link(self, repo_id: str, path: str, reuse: bool = True) -> str:
        params = {"p": path}
        if reuse:
            params["reuse"] = "1"
        link = self._json("GET", f"/api2/repos/{repo_id}/file/", params=params)
        if not isinstance(link, str):
            raise SeafileError("unexpected download link response")
        return link

    def download(self, link: str, dest: Path) -> None:
        """Stream a file from a download link to dest (rewritten to the internal URL)."""
        url = self.internal_link(link)
        try:
            with httpx.Client(timeout=get_settings().seafile_timeout * 10, transport=_default_transport) as c:
                with c.stream("GET", url) as r:
                    if r.status_code >= 400:
                        raise SeafileError(f"download failed: HTTP {r.status_code}")
                    with open(dest, "wb") as f:
                        for chunk in r.iter_bytes(1 << 20):
                            f.write(chunk)
        except httpx.HTTPError as e:
            raise SeafileUnavailable(type(e).__name__) from None

    # -- uploads (the OneDrive import) ------------------------------------------------------

    def create_repo(self, name: str) -> str:
        data = self._json("POST", "/api2/repos/", data={"name": name})
        return data["repo_id"]

    def upload_link(self, repo_id: str) -> str:
        link = self._json("GET", f"/api2/repos/{repo_id}/upload-link/", params={"p": "/"})
        if not isinstance(link, str):
            raise SeafileError("unexpected upload link response")
        return link

    def upload_file(self, link: str, local: Path, folder: str, mtime: float) -> dict[str, Any]:
        """Stream one file into folder (created as needed) with mtime as its modified date.
        Never replaces: a file of the same name would be stored as 'name (1)'."""
        rel = folder.strip("/")
        data = {"parent_dir": "/", "replace": "0",
                "last_modify": datetime.fromtimestamp(int(mtime), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if rel:
            data["relative_path"] = rel
        url = self.internal_link(link)
        url += ("&" if "?" in url else "?") + "ret-json=1"
        try:
            with local.open("rb") as fh, httpx.Client(timeout=httpx.Timeout(60.0, write=600.0, read=600.0),
                                                       transport=_default_transport) as c:
                r = c.post(url, data=data, files={"file": (local.name, fh, "application/octet-stream")},
                           headers={"Authorization": f"Token {self.token}"} if self.token else {})
        except httpx.HTTPError as e:
            raise SeafileUnavailable(type(e).__name__) from None
        if r.status_code == 401:
            raise SeafileAuthError("token rejected")
        if r.status_code >= 400:
            raise SeafileError(f"upload failed: HTTP {r.status_code}: {r.text[:200]}")
        out = r.json()
        return out[0] if isinstance(out, list) else out

    def internal_link(self, link: str) -> str:
        if self.public_url and self.base_url != self.public_url and link.startswith(self.public_url):
            return self.base_url + link[len(self.public_url):]
        return link


def _join(parent: str, name: str) -> str:
    parent = parent if parent.endswith("/") else parent + "/"
    return parent + name


# Tests swap this for an httpx.MockTransport.
_default_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    global _default_transport
    _default_transport = transport
