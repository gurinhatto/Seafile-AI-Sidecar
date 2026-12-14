"""Weekly music worker for the story player.

Finds freely licensed instrumental tracks on archive.org (only CC0 and plain CC BY),
cuts a story-sized clip of each, and keeps them in one folder:

    <dir>/catalog.json      every track, with title, artist, licence, source link
    <dir>/<track id>.mp3    the clip
    <dir>/rejected.json     archive.org items never to pick again (optional)

Each run adds a few new tracks per style until a style has --max-per-style. Tracks are
never changed or renamed once added, so phones that already have them stay in step. The
worker runs this weekly in the nightly window; by hand (in the worker container):

    python -m memories.music.fetch --dir /opt/memories/data/music --per-style 1 --styles jazzy
    python -m memories.music.fetch --dir /opt/memories/data/music --reject jazzy-1a2b3c4d

--reject removes a track that turned out unfit (vocals, wrong mood) and never picks its
archive.org item again. Do it before phones download it: one that has it keeps its copy.

Needs: the standard library and ffmpeg/ffprobe. Adapted from tools/music/fetch_music.py in
the app repo (spec: Notion, "Weekly story music: spec for the service").
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import catalog as cat

# style id -> words to look for. Ids match the built-in sounds in the apps.
STYLES = {
    "memory": ["nostalgia", "reflective piano", "sentimental"],
    "journey": ["travel", "journey", "road"],
    "celebrate": ["celebration", "happy", "festive"],
    "people": ["friendship", "warm acoustic", "gentle"],
    "best": ["uplifting", "inspiring", "triumphant"],
    "calm": ["calm", "relaxing", "peaceful"],
    "adventure": ["adventure", "exploration", "action"],
    "sports": ["sport", "energetic", "motivation"],
    "night": ["night", "nocturne", "dark ambient"],
    "jazzy": ["jazz", "swing", "bossa nova"],
    "dance": ["dance", "electronic", "house"],
    "samba": ["samba", "latin", "brazil"],
    "ocean": ["ocean", "sea", "waves"],
    "forest": ["forest", "nature", "woodland"],
    "party": ["party", "upbeat", "disco"],
    "romantic": ["romantic", "love", "waltz"],
    "retro": ["retro", "80s", "synthwave"],
    "cinematic": ["cinematic", "film score", "orchestral"],
    "sunrise": ["sunrise", "morning", "dawn"],
    "rain": ["rain", "rainy day", "melancholy"],
    "roadtrip": ["road trip", "driving", "country"],
    "birthday": ["birthday", "playful", "children"],
    "wedding": ["wedding", "classical", "strings"],
    "family": ["family", "folk", "acoustic guitar"],
    "winter": ["winter", "snow", "christmas instrumental"],
    "summer": ["summer", "tropical", "beach"],
    "lofi": ["lofi", "chillhop", "downtempo"],
    "epic": ["epic", "trailer", "heroic"],
    "playful": ["playful", "quirky", "comedy"],
    "funky": ["funk", "groove", "soul"],
    "reggae": ["reggae", "island", "ska"],
}

# Keeps vocals, recordings of gigs and talks out. Wanted: music with no singing.
WANT = ('(subject:instrumental OR title:instrumental OR subject:ambient OR subject:"background music" '
        'OR subject:"royalty free" OR subject:"no vocals")')
AVOID = re.compile(r"\b(live|concert|podcast|interview|sermon|lecture|radio|vocal|feat|ft|remix|mixtape|dj|album|"
                   r"compilation|audiobook|speech|karaoke|session|show)\b", re.I)
LICENCE_OK = re.compile(r"publicdomain/zero/|/licenses/by/\d", re.I)  # CC0 or plain CC BY: no NC, ND, SA
SEARCH = "https://archive.org/advancedsearch.php"
META = "https://archive.org/metadata/"
DL = "https://archive.org/download/"
UA = {"User-Agent": "OrangeDrive-music-worker/1.0 (personal photo app)"}
CLIP_SECONDS = 120
PAUSE = 1.0  # seconds between requests: be polite to archive.org


def _first(v, default: str = "") -> str:
    if isinstance(v, list):
        return str(v[0]) if v else default
    return str(v) if v else default


def get_json(url: str) -> dict:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40) as r:
                return json.load(r)
        except Exception:  # network hiccup: wait and try again
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))
    return {}


def candidates(words: list[str], strict: bool = True) -> list[dict]:
    """Items on archive.org that match one of the words, most downloaded first."""
    out = []
    for w in words:
        q = f'mediatype:audio AND (subject:"{w}" OR title:"{w}") AND (licenseurl:*zero* OR licenseurl:*by*)'
        if strict:
            q += " AND " + WANT
        url = SEARCH + "?" + urllib.parse.urlencode(
            [("q", q), ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "creator"), ("fl[]", "licenseurl"),
             ("sort[]", "downloads desc"), ("rows", "60"), ("output", "json")])
        try:
            docs = get_json(url).get("response", {}).get("docs", [])
        except Exception as e:
            print(f"  search failed for {w!r}: {e}", file=sys.stderr)
            continue
        out.extend(docs)
        time.sleep(PAUSE)
    return out


def pick_file(identifier: str):
    """The best MP3 in an item: 45 s to 10 min long, at most 20 MB. (name, seconds, size, title) or None."""
    meta = get_json(META + urllib.parse.quote(identifier))
    time.sleep(PAUSE)
    files = []
    for f in meta.get("files", []):
        if "MP3" not in str(f.get("format", "")):
            continue
        try:
            secs = float(f.get("length", 0))
            size = int(f.get("size", 0))
        except (TypeError, ValueError):
            continue
        if 45 <= secs <= 600 and 0 < size <= 20_000_000:
            files.append((f["name"], secs, size, f.get("title")))
    if not files:
        return None
    return random.choice(files[:12])  # a whole album: keep to the few the author put first


def make_clip(src_url: str, dest: str) -> float | None:
    """Download one track and cut a clip with a soft start and end, loudness evened out.
    Returns its length in seconds, or None (too short, or ffmpeg failed)."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = os.path.join(tmp, "in.mp3")
        req = urllib.request.Request(src_url, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r, open(raw, "wb") as f:
            while chunk := r.read(1 << 16):
                f.write(chunk)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", raw],
                               capture_output=True, text=True)
        try:
            total = float(probe.stdout.strip() or 0)
        except ValueError:
            total = 0.0
        if total < 30:
            return None
        start = 0 if total <= CLIP_SECONDS + 10 else min(8, total - CLIP_SECONDS)
        length = min(CLIP_SECONDS, total - start)
        fade = max(1, min(3, length / 10))
        af = f"afade=t=in:d=1,afade=t=out:st={length - fade:.1f}:d={fade:.1f},loudnorm=I=-18:TP=-2:LRA=11"
        part = dest + ".part"
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(start), "-t", f"{length:.1f}", "-i", raw, "-vn",
                            "-af", af, "-ac", "2", "-ar", "44100", "-b:a", "96k", "-f", "mp3", part],
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(part):
            print("  ffmpeg failed:", r.stderr[-200:], file=sys.stderr)
            if os.path.exists(part):
                os.remove(part)
            return None
        os.replace(part, dest)  # the file only appears complete
        return length


def run(music_dir: Path, per_style: int = 3, max_per_style: int = 10, styles: list[str] | None = None,
        loose: bool = False, dry_run: bool = False) -> int:
    """Add up to per_style new tracks to each style. Returns how many were added."""
    music_dir.mkdir(parents=True, exist_ok=True)
    catalog = cat.load(music_dir)
    skip = {t.get("source_id") for t in catalog["tracks"]} | cat.rejected(music_dir)
    added = 0
    for style in [s for s in (styles or STYLES) if s in STYLES]:
        mine = [t for t in catalog["tracks"] if t.get("style") == style]
        want = min(per_style, max_per_style - len(mine))
        if want <= 0:
            continue
        print(f"{style}: have {len(mine)}, adding up to {want}")
        pool = candidates(STYLES[style], strict=not loose)
        random.shuffle(pool)
        got = 0
        seen: set[str] = set()
        for doc in pool:
            if got >= want:
                break
            ident = doc.get("identifier")
            lic = _first(doc.get("licenseurl"))
            title = _first(doc.get("title"))
            if (not ident or ident in seen or ident in skip or not LICENCE_OK.search(lic) or AVOID.search(title)
                    or "various" in str(doc.get("creator", "")).lower()):
                continue
            seen.add(ident)
            try:
                picked = pick_file(ident)
            except Exception as e:
                print(f"  metadata failed for {ident}: {e}", file=sys.stderr)
                continue
            if not picked:
                continue
            name, _secs, _size, ftitle = picked
            track_title = (_first(ftitle) or title or ident).strip()
            if AVOID.search(track_title):
                continue
            creator = doc.get("creator")
            creator = ", ".join(creator) if isinstance(creator, list) else (creator or "Unknown artist")
            tid = f"{style}-" + hashlib.sha1(f"{ident}/{name}".encode()).hexdigest()[:8]
            print(f"  + {track_title[:50]} - {creator[:30]} [{'CC0' if 'zero' in lic else 'CC BY'}]")
            if dry_run:
                got += 1
                continue
            dest = music_dir / f"{tid}.mp3"
            try:
                length = make_clip(DL + urllib.parse.quote(ident) + "/" + urllib.parse.quote(name), str(dest))
            except Exception as e:
                print("  download failed:", e, file=sys.stderr)
                continue
            if not length or not dest.is_file():
                continue
            catalog["tracks"].append({
                "id": tid, "style": style, "title": track_title, "artist": creator,
                "license": "CC0" if "zero" in lic else "CC BY", "license_url": lic,
                "source": f"https://archive.org/details/{ident}", "source_id": ident,
                "seconds": round(length), "bytes": dest.stat().st_size,
                "added": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            })
            skip.add(ident)
            got += 1
            added += 1
            catalog["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            cat.save(music_dir, catalog)  # after every track: safe to stop at any point
            time.sleep(PAUSE)
        if got < want:
            print(f"  only found {got} of {want} for {style}")
    if not dry_run:
        # Mark the run even when nothing new was found, so the weekly check sees it.
        catalog["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cat.save(music_dir, catalog)
    print(f"done: {added} new tracks, {len(catalog['tracks'])} in the library")
    return added


def reject(music_dir: Path, track_id: str) -> bool:
    """Remove a track and never pick its archive.org item again."""
    catalog = cat.load(music_dir)
    track = next((t for t in catalog["tracks"] if t.get("id") == track_id), None)
    if track is None:
        return False
    catalog["tracks"] = [t for t in catalog["tracks"] if t.get("id") != track_id]
    cat.save(music_dir, catalog)
    f = cat.track_file(music_dir, track_id)
    if f:
        f.unlink()
    rej = cat.rejected(music_dir) | {track.get("source_id")}
    tmp = music_dir / "rejected.json.tmp"
    tmp.write_text(json.dumps(sorted(x for x in rej if x), indent=1))
    os.replace(tmp, music_dir / "rejected.json")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", required=True, help="music folder (made if missing)")
    ap.add_argument("--per-style", type=int, default=3, help="new tracks to add per style in this run")
    ap.add_argument("--max-per-style", type=int, default=10, help="stop adding to a style at this many")
    ap.add_argument("--styles", default="", help="comma list of style ids; default all")
    ap.add_argument("--loose", action="store_true", help="also accept tracks not tagged instrumental")
    ap.add_argument("--dry-run", action="store_true", help="list what would be added, download nothing")
    ap.add_argument("--reject", metavar="TRACK_ID", help="remove this track and never pick its source again")
    a = ap.parse_args(argv)
    music_dir = Path(a.dir)
    if a.reject:
        ok = reject(music_dir, a.reject)
        print("removed" if ok else f"no track {a.reject}")
        return 0 if ok else 1
    styles = [s.strip() for s in a.styles.split(",") if s.strip()] or None
    run(music_dir, a.per_style, a.max_per_style, styles, a.loose, a.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
