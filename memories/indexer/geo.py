"""Offline reverse geocoding with GeoNames cities1000.

Run scripts/download_geonames.sh once; it puts cities1000.txt and
countryInfo.txt in DATA_DIR/geonames. Coordinates never leave the Pi.
"""

from __future__ import annotations

import logging
import math
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

EARTH_KM = 6371.0
MAX_KM = 100.0


class Geocoder:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._xyz: np.ndarray | None = None
        self._labels: list[str] = []
        self._lock = threading.Lock()
        self._loaded = False

    @property
    def available(self) -> bool:
        self._load()
        return self._xyz is not None

    def _load(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            cities = self.folder / "cities1000.txt"
            if not cities.exists():
                log.warning("GeoNames file %s missing: place names disabled", cities)
                return
            countries: dict[str, str] = {}
            info = self.folder / "countryInfo.txt"
            if info.exists():
                for line in info.read_text(encoding="utf-8").splitlines():
                    if line and not line.startswith("#"):
                        cols = line.split("\t")
                        if len(cols) > 4:
                            countries[cols[0]] = cols[4]
            lats, lons, labels = [], [], []
            with cities.open(encoding="utf-8") as f:
                for line in f:
                    cols = line.rstrip("\n").split("\t")
                    if len(cols) < 9:
                        continue
                    try:
                        lats.append(float(cols[4]))
                        lons.append(float(cols[5]))
                    except ValueError:
                        continue
                    cc = cols[8]
                    labels.append(f"{cols[1]}, {countries.get(cc, cc)}" if cc else cols[1])
            self._xyz = to_xyz(np.array(lats), np.array(lons))
            self._labels = labels
            log.info("loaded %d places", len(labels))

    def lookup(self, lat: float, lon: float) -> str | None:
        self._load()
        if self._xyz is None:
            return None
        p = to_xyz(np.array([lat]), np.array([lon]))[0]
        dots = self._xyz @ p
        i = int(np.argmax(dots))
        km = EARTH_KM * math.acos(max(-1.0, min(1.0, float(dots[i]))))
        return self._labels[i] if km <= MAX_KM else None


def to_xyz(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    la, lo = np.radians(lat), np.radians(lon)
    return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], axis=1).astype(np.float32)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(a))


_geocoder: Geocoder | None = None


def get_geocoder() -> Geocoder:
    global _geocoder
    if _geocoder is None:
        from ..config import get_settings

        _geocoder = Geocoder(get_settings().geonames_dir)
    return _geocoder
