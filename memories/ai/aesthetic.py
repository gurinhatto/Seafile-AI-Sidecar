"""LAION aesthetic predictor: how nice a photo looks, about 1 to 10.

A linear head (LAION-AI/aesthetic-predictor, MIT licence) on OpenAI CLIP ViT-B/32
image embeddings. It needs its own ViT-B/32 image encoder: the head was trained on
that embedding space, so MobileCLIP embeddings cannot be reused.

Files (scripts/fetch_models.sh):
  aesthetic/vision_model.onnx           CLIP ViT-B/32 image encoder (Xenova export, int8)
  aesthetic/sa_0_4_vit_b_32_linear.pth  the head, a PyTorch state dict (read without PyTorch)
"""

from __future__ import annotations

import io
import pickle
import threading
import zipfile
from pathlib import Path

import numpy as np
from PIL import Image

from ..config import Settings
from .clip import normalize
from .runtime import input_dtype, load_session

SIZE = 224
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32).reshape(3, 1, 1)
STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32).reshape(3, 1, 1)


def load_linear_head(path: Path) -> tuple[np.ndarray, float]:
    """Read the weight, flattened to (D,), and the bias from a PyTorch .pth zip or an .npz."""
    if path.suffix == ".npz":
        data = np.load(path)
        return data["weight"].astype(np.float32).reshape(-1), float(np.ravel(data["bias"])[0])
    z = zipfile.ZipFile(path)
    pkl = next(n for n in z.namelist() if n.endswith("data.pkl"))
    root = pkl[: -len("data.pkl")]

    class _Unpickler(pickle.Unpickler):
        # Only the few globals a plain state dict uses; anything else is refused.
        def find_class(self, module: str, name: str):
            if module == "collections" and name == "OrderedDict":
                import collections

                return collections.OrderedDict
            if module == "torch._utils" and name == "_rebuild_tensor_v2":
                return lambda storage, offset, size, stride, *_: (storage, offset, size)
            if module == "torch" and name.endswith("Storage"):
                return name
            raise pickle.UnpicklingError(f"refusing {module}.{name}")

        def persistent_load(self, pid):
            return pid  # ('storage', 'FloatStorage', key, 'cpu', numel)

    state = _Unpickler(io.BytesIO(z.read(pkl))).load()

    def tensor(entry) -> np.ndarray:
        (_, kind, key, _, _), offset, size = entry
        if kind != "FloatStorage":
            raise ValueError(f"unexpected storage {kind}")
        raw = np.frombuffer(z.read(f"{root}data/{key}"), dtype="<f4")
        n = int(np.prod(size))
        return raw[offset : offset + n].reshape(size).astype(np.float32)

    weight = next(v for k, v in state.items() if k.endswith("weight"))
    bias = next(v for k, v in state.items() if k.endswith("bias"))
    return tensor(weight).reshape(-1), float(tensor(bias).reshape(-1)[0])


class AestheticModel:
    def __init__(self, settings: Settings) -> None:
        self.version = settings.aesthetic_model_version
        self.session = load_session(settings.model_path(settings.aesthetic_image_model))
        head = settings.model_path(settings.aesthetic_head)
        self.weight = self.bias = None
        if self.session is not None and head.exists():
            self.weight, self.bias = load_linear_head(head)
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.session is not None and self.weight is not None

    def preprocess(self, img: Image.Image) -> np.ndarray:
        img = img.convert("RGB")
        s = SIZE / min(img.size)
        img = img.resize((max(SIZE, round(img.width * s)), max(SIZE, round(img.height * s))), Image.BICUBIC)
        left, top = (img.width - SIZE) // 2, (img.height - SIZE) // 2
        x = np.asarray(img.crop((left, top, left + SIZE, top + SIZE)), dtype=np.float32).transpose(2, 0, 1) / 255.0
        return ((x - MEAN) / STD)[None]

    def embed(self, img: Image.Image) -> np.ndarray:
        x = self.preprocess(img).astype(input_dtype(self.session))
        outs = self.session.get_outputs()
        name = next((o.name for o in outs if "embed" in o.name.lower()), outs[0].name)
        with self._lock:
            out = self.session.run([name], {self.session.get_inputs()[0].name: x})[0]
        return normalize(out.reshape(out.shape[0], -1)[0])

    def score(self, img: Image.Image) -> float:
        e = self.embed(img)
        return float(self.weight @ e) + self.bias


def normalized(score: float | None) -> float | None:
    """Map the LAION score (typical photos 4 to 7) to 0..1 for story picking."""
    if score is None:
        return None
    return min(1.0, max(0.0, (score - 4.0) / 3.0))
