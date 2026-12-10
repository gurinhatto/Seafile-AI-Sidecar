"""Thumbnails (256 px and 1024 px WebP), video frames, and image measures.

Thumbnails are content-addressed (by content hash) so two copies of the same
file share one thumbnail and the reverse proxy can cache them forever.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover - HEIC support is optional in dev
    pass

SIZES = (256, 1024)
Image.MAX_IMAGE_PIXELS = 200_000_000  # panoramas


def thumb_key(content_hash: str) -> str:
    return f"{content_hash[:2]}/{content_hash}"


def thumb_path(thumbs_dir: Path, key: str, size: int) -> Path:
    return thumbs_dir / f"{key}_{size}.webp"


def video_frame(video: Path, duration: float | None, dest: Path) -> None:
    at = 1.0 if (duration is None or duration > 2) else 0.0
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-ss", f"{at}", "-i", str(video),
         "-frames:v", "1", "-q:v", "3", str(dest)],
        check=True,
        timeout=120,
        capture_output=True,
    )
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError("ffmpeg produced no frame")


@dataclass
class ThumbResult:
    width: int
    height: int
    phash: int
    sharpness: float
    brightness: float


def load_oriented(path: Path) -> Image.Image:
    img = Image.open(path)
    img.draft("RGB", (2048, 2048))  # fast JPEG decode at reduced size
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    return img.convert("RGB")


def make_thumbs(source: Path, kind: str, duration: float | None, thumbs_dir: Path, key: str) -> ThumbResult:
    """Write both thumbnail sizes and return size and image measures."""
    with tempfile.TemporaryDirectory() as td:
        src = source
        if kind == "video":
            src = Path(td) / "frame.jpg"
            video_frame(source, duration, src)
        # Original size, respecting orientation.
        with Image.open(src) as probe:
            w, h = probe.size
            try:
                orientation = probe.getexif().get(0x0112, 1)
            except Exception:
                orientation = 1
        if orientation in (5, 6, 7, 8):
            w, h = h, w
        img = load_oriented(src)

    big = img.copy()
    big.thumbnail((SIZES[1], SIZES[1]), Image.LANCZOS)
    small = big.copy()
    small.thumbnail((SIZES[0], SIZES[0]), Image.LANCZOS)
    out_big = thumb_path(thumbs_dir, key, SIZES[1])
    out_small = thumb_path(thumbs_dir, key, SIZES[0])
    out_big.parent.mkdir(parents=True, exist_ok=True)
    _atomic_save(big, out_big, quality=82)
    _atomic_save(small, out_small, quality=78)

    gray = np.asarray(big.convert("L"), dtype=np.float32)
    return ThumbResult(w, h, phash(big), laplacian_variance(gray), float(gray.mean() / 255.0))


def _atomic_save(img: Image.Image, dest: Path, quality: int) -> None:
    tmp = dest.with_suffix(".tmp")
    img.save(tmp, "WEBP", quality=quality, method=4)
    tmp.replace(dest)


def phash(img: Image.Image) -> int:
    """64-bit DCT perceptual hash, returned as a signed int for SQLite."""
    import cv2

    small = np.asarray(img.convert("L").resize((32, 32), Image.LANCZOS), dtype=np.float32)
    dct = cv2.dct(small)[:8, :8]
    med = np.median(dct.flatten()[1:])
    bits = (dct > med).flatten()
    value = 0
    for b in bits:
        value = (value << 1) | int(b)
    return value - (1 << 64) if value >= (1 << 63) else value


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


def laplacian_variance(gray: np.ndarray) -> float:
    import cv2

    return float(cv2.Laplacian(gray, cv2.CV_32F).var())
