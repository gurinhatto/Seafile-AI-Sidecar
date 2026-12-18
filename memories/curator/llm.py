"""A small client for an OpenAI-compatible chat endpoint (Ollama, llama.cpp's llama-server).

Only what the curator needs: one request with optional images, a JSON answer.
Images go as base64 JPEG data URLs, small (LLM_IMAGE_SIZE), because a vision
model's time grows with the number of image tokens.
"""

from __future__ import annotations

import base64
import io
import json
import re

import httpx
from PIL import Image

from ..config import Settings

_transport: httpx.BaseTransport | None = None  # tests plug a fake model in here


def set_transport(t: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = t


class LlmUnavailable(Exception):
    """The model server cannot be reached; the job goes back to the queue untouched."""


class LlmBadAnswer(Exception):
    """The model answered, but not with the JSON asked for."""


def image_url(img: Image.Image, size: int) -> str:
    img = img.convert("RGB")
    img.thumbnail((size, size))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


_THINK = re.compile(r"<think>.*?</think>", re.S)


_STRING = r'"((?:[^"\\]|\\.)*)"'
_PAIR = re.compile(r'"(\w+)"\s*:\s*' + _STRING)
_ARRAY = re.compile(r'"(\w+)"\s*:\s*\[([^\]]*)\]')


def salvage(text: str) -> dict:
    """What can be read from an answer cut off at the token limit: every complete
    "key": "string" and every closed "key": [...] list of strings."""
    out: dict = {}
    for key, raw in _PAIR.findall(text):
        try:
            out.setdefault(key, json.loads(f'"{raw}"'))
        except json.JSONDecodeError:
            continue
    for key, body in _ARRAY.findall(text):
        out.setdefault(key, [json.loads(f'"{v}"') for v in re.findall(_STRING, body)])
    return out


def parse_json(text: str) -> dict:
    """The first JSON object in the answer; tolerates thinking blocks and code fences.
    An answer cut off mid-way keeps its complete parts (marked "_partial")."""
    text = _THINK.sub("", text or "")
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            out = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            out = None
        if isinstance(out, dict):
            return out
    if start >= 0:
        part = salvage(text[start:])
        if part:
            return part | {"_partial": True}
    raise LlmBadAnswer(f"no JSON object in: {text[:200]!r}")


def _full_name(name: str) -> str:
    """Ollama names without a tag mean :latest."""
    name = name.strip()
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"


class LlmClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.threads: int | None = None  # overrides LLM_THREADS (the curator's idle-time mode)
        self.http = httpx.Client(base_url=settings.llm_url, timeout=settings.llm_timeout, transport=_transport)
        # Set by model_installed(): on Ollama the curator uses its own /api/chat, which takes
        # options the OpenAI-style endpoint ignores (the thread count above all).
        self.ollama = False

    def close(self) -> None:
        self.http.close()

    # -- the model itself (Ollama only) ---------------------------------------------------

    def model_installed(self) -> bool | None:
        """True or False on Ollama; None on a server without Ollama's API (llama-server):
        there the model is whatever the server was started with."""
        try:
            r = self.http.get("/api/tags", timeout=30)
        except httpx.TransportError as e:
            raise LlmUnavailable(f"{type(e).__name__}: {e}") from None
        if r.status_code == 404:
            self.ollama = False
            return None
        if r.status_code >= 400:
            raise LlmUnavailable(f"HTTP {r.status_code} from /api/tags")
        self.ollama = True
        want = _full_name(self.settings.llm_model)
        names = {_full_name(m.get("name") or m.get("model") or "") for m in r.json().get("models", [])}
        return want in names

    def pull(self, progress=None) -> None:
        """Download LLM_MODEL into Ollama. Calls progress(status, completed, total) as it goes."""
        body = {"model": self.settings.llm_model, "stream": True}
        # No overall limit (a few GB over a slow link), but a stalled download fails after 10 minutes.
        timeout = httpx.Timeout(30.0, read=600.0)
        try:
            with self.http.stream("POST", "/api/pull", json=body, timeout=timeout) as r:
                if r.status_code >= 400:
                    r.read()
                    raise LlmBadAnswer(f"pull failed: HTTP {r.status_code}: {r.text[:200]}")
                for line in r.iter_lines():
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("error"):
                        raise LlmBadAnswer(f"pull failed: {msg['error']}")
                    if progress:
                        progress(msg.get("status", ""), msg.get("completed"), msg.get("total"))
                    if msg.get("status") == "success":
                        return
        except httpx.TransportError as e:
            raise LlmUnavailable(f"pull interrupted: {type(e).__name__}: {e}") from None
        raise LlmBadAnswer("pull ended without success")

    def unload(self) -> bool:
        """Ask Ollama to drop LLM_MODEL from memory now (keep_alive 0). False on other servers
        or when it cannot be reached; it is only a courtesy, the next question loads it again."""
        try:
            r = self.http.post("/api/generate", json={"model": self.settings.llm_model, "keep_alive": 0}, timeout=60)
        except httpx.TransportError:
            return False
        return r.status_code < 400

    def ask_json(self, system: str, prompt: str, images: list[Image.Image] | None = None,
                 temperature: float = 0.2, max_tokens: int = 400, schema: dict | None = None) -> dict:
        """schema (Ollama): a JSON schema the answer is forced to follow, e.g. labels from a fixed
        list and at most N of them, so the model cannot ramble past the token limit."""
        size = self.settings.llm_image_size
        if self.ollama:
            # Ollama's own API: images as bare base64, and options such as num_thread. Without
            # num_thread Ollama counts every core of the board, not the ones its container may
            # use, and the extra threads wait on each other (8 threads on 2 cores: ~10x slower).
            user: dict = {"role": "user", "content": prompt}
            if images:
                user["images"] = [image_url(im, size).split(",", 1)[1] for im in images]
            options: dict = {"temperature": temperature, "num_predict": max_tokens}
            threads = self.settings.llm_threads if self.threads is None else self.threads
            if threads > 0:
                options["num_thread"] = threads
            path = "/api/chat"
            body = {
                "model": self.settings.llm_model,
                "messages": [{"role": "system", "content": system}, user],
                "stream": False,
                "format": schema or "json",
                "options": options,
                # Qwen3-VL "thinking" builds write a long reasoning first: minutes per answer on a
                # Pi, and it can use up num_predict before the JSON. The tasks need no reasoning.
                "think": False,
            }
        else:
            content: list[dict] | str = prompt
            if images:
                content = [{"type": "image_url", "image_url": {"url": image_url(im, size)}}
                           for im in images] + [{"type": "text", "text": prompt}]
            path = "/v1/chat/completions"
            body = {
                "model": self.settings.llm_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": False,
                "response_format": {"type": "json_object"},
            }
        try:
            r = self.http.post(path, json=body)
            if self.ollama and r.status_code == 400 and "think" in r.text.lower():
                body.pop("think")  # an Ollama build or model that does not know the flag
                r = self.http.post(path, json=body)
        except httpx.TimeoutException:
            # The server is up but this job is too slow: it counts as a failed attempt, so one
            # heavy photo cannot be retried all night (after MAX_JOB_ATTEMPTS it is set aside).
            raise LlmBadAnswer(f"no answer within {self.settings.llm_timeout} s (LLM_TIMEOUT)") from None
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            # The server took the request and died while working on it (crash, out of memory):
            # also an attempt, or a job that kills the server would be retried forever.
            raise LlmBadAnswer(f"the model server dropped the request: {type(e).__name__}: {e}") from None
        except httpx.TransportError as e:  # refused, reset: the server is down
            raise LlmUnavailable(f"{type(e).__name__}: {e}") from None
        if r.status_code in (502, 503, 504):
            raise LlmUnavailable(f"HTTP {r.status_code}")
        if r.status_code == 404 and "model" in r.text.lower():
            raise LlmUnavailable(f"model {self.settings.llm_model!r} not found; pull it first")
        if r.status_code >= 400:
            raise LlmBadAnswer(f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            data = r.json()
            text = data["message"]["content"] if self.ollama else data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LlmBadAnswer(f"unexpected reply: {r.text[:200]}") from None
        return parse_json(text)
