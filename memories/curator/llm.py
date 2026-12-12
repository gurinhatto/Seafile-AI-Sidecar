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


def parse_json(text: str) -> dict:
    """The first JSON object in the answer; tolerates thinking blocks and code fences."""
    text = _THINK.sub("", text or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise LlmBadAnswer(f"no JSON object in: {text[:200]!r}")
    try:
        out = json.loads(text[start : end + 1])
    except json.JSONDecodeError as e:
        raise LlmBadAnswer(f"bad JSON: {e}") from None
    if not isinstance(out, dict):
        raise LlmBadAnswer("JSON is not an object")
    return out


class LlmClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.http = httpx.Client(base_url=settings.llm_url, timeout=settings.llm_timeout, transport=_transport)

    def close(self) -> None:
        self.http.close()

    def ask_json(self, system: str, prompt: str, images: list[Image.Image] | None = None,
                 temperature: float = 0.2, max_tokens: int = 400) -> dict:
        content: list[dict] | str = prompt
        if images:
            content = [{"type": "image_url", "image_url": {"url": image_url(im, self.settings.llm_image_size)}}
                       for im in images] + [{"type": "text", "text": prompt}]
        body = {
            "model": self.settings.llm_model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
        try:
            r = self.http.post("/v1/chat/completions", json=body)
        except httpx.TimeoutException:
            # The server is up but this job is too slow: it counts as a failed attempt, so one
            # heavy photo cannot be retried all night (after MAX_JOB_ATTEMPTS it is set aside).
            raise LlmBadAnswer(f"no answer within {self.settings.llm_timeout} s (LLM_TIMEOUT)") from None
        except httpx.TransportError as e:  # refused, reset: the server is down
            raise LlmUnavailable(f"{type(e).__name__}: {e}") from None
        if r.status_code in (502, 503, 504):
            raise LlmUnavailable(f"HTTP {r.status_code}")
        if r.status_code == 404 and "model" in r.text.lower():
            raise LlmUnavailable(f"model {self.settings.llm_model!r} not found; pull it first")
        if r.status_code >= 400:
            raise LlmBadAnswer(f"HTTP {r.status_code}: {r.text[:200]}")
        try:
            text = r.json()["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LlmBadAnswer(f"unexpected reply: {r.text[:200]}") from None
        return parse_json(text)
