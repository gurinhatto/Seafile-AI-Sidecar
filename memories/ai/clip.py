"""MobileCLIP image and text encoders (ONNX) for search by meaning and tags.

Expected files (see scripts/fetch_models.md): a vision model, a text model and
a HuggingFace tokenizer.json. Input and output names are read from the model,
so both the Xenova/transformers.js exports and open_clip exports work.
"""

from __future__ import annotations

import logging
import threading

import numpy as np
from PIL import Image

from ..config import Settings
from .runtime import input_dtype, load_session

log = logging.getLogger(__name__)


def _floats(s: str) -> np.ndarray:
    return np.array([float(x) for x in s.split(",")], dtype=np.float32).reshape(3, 1, 1)


def _pick_output(session) -> str:
    outs = session.get_outputs()
    for o in outs:
        if "embed" in o.name.lower():
            return o.name
    for o in outs:
        if len(o.shape) == 2:
            return o.name
    return outs[0].name


def normalize(v: np.ndarray) -> np.ndarray:
    v = v.astype(np.float32)
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.maximum(n, 1e-12)


class Clip:
    def __init__(self, settings: Settings, load_image: bool = True, load_text: bool = True) -> None:
        self.settings = settings
        self.version = settings.clip_model_version
        self.size = settings.clip_image_size
        self.mean = _floats(settings.clip_mean)
        self.std = _floats(settings.clip_std)
        self._lock = threading.Lock()
        self.image_sess = load_session(settings.model_path(settings.clip_image_model)) if load_image else None
        self.text_sess = None
        self.tokenizer = None
        if load_text:
            self.text_sess = load_session(settings.model_path(settings.clip_text_model))
            tok_path = settings.model_path(settings.clip_tokenizer)
            if self.text_sess is not None and tok_path.exists():
                from tokenizers import Tokenizer

                self.tokenizer = Tokenizer.from_file(str(tok_path))
            elif self.text_sess is not None:
                log.warning("tokenizer %s missing: text search disabled", tok_path)
                self.text_sess = None

    @property
    def image_ready(self) -> bool:
        return self.image_sess is not None

    @property
    def text_ready(self) -> bool:
        return self.text_sess is not None and self.tokenizer is not None

    # -- image -------------------------------------------------------------

    def preprocess(self, img: Image.Image) -> np.ndarray:
        img = img.convert("RGB")
        w, h = img.size
        scale = self.size / min(w, h)
        img = img.resize((max(self.size, round(w * scale)), max(self.size, round(h * scale))), Image.BILINEAR)
        w, h = img.size
        left, top = (w - self.size) // 2, (h - self.size) // 2
        img = img.crop((left, top, left + self.size, top + self.size))
        x = np.asarray(img, dtype=np.float32).transpose(2, 0, 1) / 255.0
        return ((x - self.mean) / self.std)[None]

    def encode_image(self, img: Image.Image) -> np.ndarray:
        assert self.image_sess is not None
        x = self.preprocess(img).astype(input_dtype(self.image_sess))
        name = self.image_sess.get_inputs()[0].name
        with self._lock:
            out = self.image_sess.run([_pick_output(self.image_sess)], {name: x})[0]
        return normalize(out.reshape(out.shape[0], -1)[0])

    # -- text ----------------------------------------------------------------

    def tokenize(self, texts: list[str]) -> np.ndarray:
        assert self.tokenizer is not None
        ctx = self.settings.clip_context_length
        ids = np.zeros((len(texts), ctx), dtype=np.int64)
        for i, t in enumerate(texts):
            enc = self.tokenizer.encode(t.lower()).ids
            if len(enc) > ctx:
                enc = enc[: ctx - 1] + [enc[-1]]  # keep the end-of-text token
            ids[i, : len(enc)] = enc
        return ids

    def encode_text(self, texts: list[str]) -> np.ndarray:
        assert self.text_sess is not None
        ids = self.tokenize(texts)
        feeds = {}
        for i, inp in enumerate(self.text_sess.get_inputs()):
            if "mask" in inp.name.lower():
                feeds[inp.name] = (ids != 0).astype(input_dtype(self.text_sess, i))
            else:
                feeds[inp.name] = ids.astype(input_dtype(self.text_sess, i))
        # Some exports have a fixed batch of 1.
        fixed_batch = self.text_sess.get_inputs()[0].shape[0] == 1
        out_name = _pick_output(self.text_sess)
        with self._lock:
            if fixed_batch and len(texts) > 1:
                outs = [self.text_sess.run([out_name], {k: v[i : i + 1] for k, v in feeds.items()})[0] for i in range(len(texts))]
                out = np.concatenate(outs, axis=0)
            else:
                out = self.text_sess.run([out_name], feeds)[0]
        return normalize(out.reshape(out.shape[0], -1))
