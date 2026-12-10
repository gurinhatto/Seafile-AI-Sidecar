"""Metadata extraction with exiftool and the capture-date rules from the guide.

Date order: EXIF DateTimeOriginal (+ OffsetTimeOriginal), video creation date,
a date inside the filename, then the Seafile mtime. The chosen source is kept
in media.date_source so the app can say when a date is a guess.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PHOTO_EXT = {"jpg", "jpeg", "png", "webp", "heic", "heif"}
VIDEO_EXT = {"mp4", "mov", "m4v"}

EXIF_TAGS = [
    "-EXIF:DateTimeOriginal",
    "-EXIF:OffsetTimeOriginal",
    "-EXIF:CreateDate",
    "-XMP:DateTimeOriginal",
    "-QuickTime:CreationDate",
    "-QuickTime:CreateDate",
    "-QuickTime:Duration",
    "-QuickTime:GPSCoordinates",
    "-Composite:GPSLatitude",
    "-Composite:GPSLongitude",
    "-Make",
    "-Model",
    "-Orientation",
    "-Rotation",
    "-ImageWidth",
    "-ImageHeight",
]


def media_kind(path: str) -> str | None:
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if ext in PHOTO_EXT:
        return "photo"
    if ext in VIDEO_EXT:
        return "video"
    return None


def run_exiftool(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["exiftool", "-json", "-n", "-G", "-fast", *EXIF_TAGS, str(path)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if not out.stdout:
        return {}
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError:
        return {}
    return data[0] if data else {}


def _first(meta: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = meta.get(k)
        if v not in (None, "", "0000:00:00 00:00:00"):
            return v
    return None


def _suffix(meta: dict[str, Any], suffix: str) -> Any:
    for k, v in meta.items():
        if k.endswith(":" + suffix) and v not in (None, ""):
            return v
    return None


_EXIF_DT = re.compile(
    r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?\s*(Z|[+\-]\d{2}:?\d{2})?$"
)


def parse_exif_datetime(value: Any) -> tuple[datetime, str | None] | None:
    """'2024:03:15 14:02:11[+02:00]' -> (naive local datetime, '+02:00' or None)."""
    if not isinstance(value, str):
        return None
    m = _EXIF_DT.match(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, tz = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s))
    except ValueError:
        return None
    if dt.year < 1971:  # 1904/1970 epochs from cameras with no clock set
        return None
    return dt, normalize_offset(tz)


def normalize_offset(tz: str | None) -> str | None:
    if not tz:
        return None
    if tz == "Z":
        return "+00:00"
    tz = tz.strip()
    if re.fullmatch(r"[+\-]\d{4}", tz):
        tz = tz[:3] + ":" + tz[3:]
    return tz if re.fullmatch(r"[+\-]\d{2}:\d{2}", tz) else None


def _offset_str(dt: datetime) -> str:
    off = dt.utcoffset() or timedelta(0)
    total = int(off.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


# IMG_20240315_140211, VID_20240315_140211, PXL_20240315_140211123,
# Screenshot_20240315-140211, IMG-20240315-WA0001, 2024-03-15 14.02.11,
# signal-2024-03-15-140211, Photo 2024-03-15 at 14.02.11
_FILENAME_DT = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(\d{2})[-_.]?(\d{2})"
    r"(?:(?:[-_ .T]|\s*at\s*)(\d{2})[-_.:h]?(\d{2})[-_.:m]?(\d{2}))?"
)


def date_from_filename(name: str) -> datetime | None:
    base = name.rsplit("/", 1)[-1]
    for m in _FILENAME_DT.finditer(base):
        y, mo, d, h, mi, s = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d), int(h or 12), int(mi or 0), int(s or 0))
        except ValueError:
            continue
        if datetime(1990, 1, 1) <= dt <= datetime.now() + timedelta(days=2):
            return dt
    return None


@dataclass
class PickedDate:
    taken_local: str
    tz_offset: str | None
    source: str  # exif | video | filename | mtime


def pick_date(meta: dict[str, Any], filename: str, mtime: int | None, kind: str, default_tz: str = "UTC") -> PickedDate:
    tz = ZoneInfo(default_tz)

    # 1. EXIF DateTimeOriginal (photos; some phones also write it into videos)
    parsed = parse_exif_datetime(_first(meta, "EXIF:DateTimeOriginal", "XMP:DateTimeOriginal", "EXIF:CreateDate"))
    if parsed:
        dt, off = parsed
        off = off or normalize_offset(_first(meta, "EXIF:OffsetTimeOriginal"))
        return PickedDate(dt.isoformat(timespec="seconds"), off, "exif")

    # 2. Video creation date. QuickTime:CreationDate is local with an offset;
    #    QuickTime:CreateDate is UTC by spec, so convert it to the home time zone.
    parsed = parse_exif_datetime(_first(meta, "QuickTime:CreationDate"))
    if parsed:
        dt, off = parsed
        return PickedDate(dt.isoformat(timespec="seconds"), off, "video")
    parsed = parse_exif_datetime(_first(meta, "QuickTime:CreateDate"))
    if parsed:
        dt, _ = parsed
        local = dt.replace(tzinfo=timezone.utc).astimezone(tz)
        return PickedDate(local.replace(tzinfo=None).isoformat(timespec="seconds"), _offset_str(local), "video")

    # 3. Date in the filename (messaging apps, screenshots)
    fdt = date_from_filename(filename)
    if fdt:
        return PickedDate(fdt.isoformat(timespec="seconds"), None, "filename")

    # 4. Seafile mtime, in the home time zone
    local = datetime.fromtimestamp(mtime or 0, tz)
    return PickedDate(local.replace(tzinfo=None).isoformat(timespec="seconds"), _offset_str(local), "mtime")


@dataclass
class Extracted:
    lat: float | None
    lon: float | None
    camera: str | None
    duration: float | None
    width: int | None
    height: int | None


def extract_fields(meta: dict[str, Any]) -> Extracted:
    lat = _first(meta, "Composite:GPSLatitude")
    lon = _first(meta, "Composite:GPSLongitude")
    if lat is None or lon is None:
        coords = _first(meta, "QuickTime:GPSCoordinates")
        if isinstance(coords, str):
            parts = coords.replace(",", " ").split()
            if len(parts) >= 2:
                try:
                    lat, lon = float(parts[0]), float(parts[1])
                except ValueError:
                    lat = lon = None
    try:
        lat_f = float(lat) if lat is not None else None
        lon_f = float(lon) if lon is not None else None
    except (TypeError, ValueError):
        lat_f = lon_f = None
    if lat_f is not None and lon_f is not None and (abs(lat_f) > 90 or abs(lon_f) > 180 or (lat_f == 0 and lon_f == 0)):
        lat_f = lon_f = None

    make = _suffix(meta, "Make")
    model = _suffix(meta, "Model")
    camera = None
    if model:
        model = str(model).strip()
        make = str(make).strip() if make else ""
        camera = model if (not make or model.lower().startswith(make.lower().split()[0])) else f"{make} {model}"

    duration = _first(meta, "QuickTime:Duration")
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None

    def _int(v: Any) -> int | None:
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    return Extracted(lat_f, lon_f, camera, duration, _int(_suffix(meta, "ImageWidth")), _int(_suffix(meta, "ImageHeight")))


def looks_like_screenshot(filename: str, camera: str | None, width: int | None, height: int | None) -> bool:
    name = filename.rsplit("/", 1)[-1].lower()
    if "screenshot" in name or "screen shot" in name or name.startswith("screen_"):
        return True
    if camera or not width or not height:
        return False
    ratio = max(width, height) / max(1, min(width, height))
    return 1.95 <= ratio <= 2.40  # modern phone screens (19.5:9, 20:9, 21:9)
