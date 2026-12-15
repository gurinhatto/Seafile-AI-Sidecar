"""Optional story video: ffmpeg slideshow with a slow zoom, 1080x1920 H.264.

Rendered on request only, one at a time, at low priority, from the 1024 px
thumbnails. The worker runs each render as its own process (python -m memories
render <story id>), so crawling and indexing go on meanwhile. Set FFMPEG_VCODEC=h264_v4l2m2m (or another hardware encoder) if
`ffmpeg -encoders` on the Pi lists one that works; the default is software
x264 with -preset veryfast.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from ..config import Settings
from ..db import now
from ..indexer.thumbs import thumb_path
from ..music import catalog as music_catalog
from .builder import SHUFFLE_ALL_TITLE, SHUFFLED

W, H, FPS = 1080, 1920, 30

# Story type -> music style (the styles of memories.music.fetch, as the apps pick them).
TYPE_STYLES = {
    "on_this_day": "memory", "throwback": "memory", "trip": "journey", "event": "celebrate",
    "person": "people", "best_of": "best", "theme": "calm",
    "shuffle_month": "playful", "shuffle_year": "summer", "shuffle_all": "party",
}
MUSIC_VOLUME = 0.8


def story_kind(story: sqlite3.Row) -> str:
    """The story type, with the daily shuffles told apart by their (builder) title."""
    title = story["title"] or ""
    if title == SHUFFLE_ALL_TITLE:
        return "shuffle_all"
    if title.endswith(SHUFFLED):
        return "shuffle_year" if title[: -len(SHUFFLED)].isdigit() else "shuffle_month"
    return story["type"]


def music_style(story: sqlite3.Row) -> str:
    return TYPE_STYLES.get(story_kind(story), "calm")


def valid_music(settings: Settings, track_id: str | None) -> str | None:
    """A song id the app sent, if it is one of ours and on disk; else None (ignored)."""
    if not track_id or not isinstance(track_id, str):
        return None
    return track_id if music_catalog.track_file(settings.music_dir, track_id) else None


def _portrait_frame(src: Path, dest: Path) -> None:
    """Fit the photo on a blurred copy of itself so every slide is 1080x1920."""
    with Image.open(src) as im:
        img = im.convert("RGB")
    bg = ImageOps.fit(img, (W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    fg = img.copy()
    fg.thumbnail((W, H), Image.LANCZOS)
    scale = min(W / fg.width, H / fg.height)
    fg = fg.resize((int(fg.width * scale), int(fg.height * scale)), Image.LANCZOS)
    bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
    bg.save(dest, "JPEG", quality=92)


def render_story(conn: sqlite3.Connection, story: sqlite3.Row, settings: Settings, music: str | None = None) -> Path:
    """Write the story's video; with music (a track id), the song plays under it, looped if
    the video is longer, faded in and out."""
    items = json.loads(story["items"])
    hidden = {r[0] for r in conn.execute("SELECT media_id FROM story_hidden_media WHERE user_id = ?", (story["user_id"],))}
    keys = {
        r["id"]: r["thumb_key"]
        for r in conn.execute(
            f"SELECT id, thumb_key FROM media WHERE user_id = ? AND id IN ({','.join('?' * len(items))})",
            (story["user_id"], *[i["media_id"] for i in items]),
        )
    }
    items = [i for i in items if i["media_id"] not in hidden and keys.get(i["media_id"])]
    if not items:
        raise ValueError("story has no photos left")
    settings.stories_dir.mkdir(parents=True, exist_ok=True)
    out = settings.stories_dir / f"{story['id']}.mp4"
    vcodec = os.environ.get("FFMPEG_VCODEC", "libx264")
    song = music_catalog.track_file(settings.music_dir, music) if music else None
    with tempfile.TemporaryDirectory() as td:
        args = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
        filters = []
        total_frames = 0
        for n, item in enumerate(items):
            frame = Path(td) / f"{n:03d}.jpg"
            _portrait_frame(thumb_path(settings.thumbs_dir, keys[item["media_id"]], 1024), frame)
            args += ["-i", str(frame)]
            frames = max(1, int(item["duration"] * FPS))
            total_frames += frames
            filters.append(
                f"[{n}:v]scale={W * 2}:{H * 2},zoompan=z='min(zoom+0.0007,1.08)':"
                f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},setsar=1,format=yuv420p[v{n}]"
            )
        filters.append("".join(f"[v{n}]" for n in range(len(items))) + f"concat=n={len(items)}:v=1:a=0[out]")
        maps = ["-map", "[out]"]
        if song is not None:
            # The song is input n (the slides are 0..n-1), looped when shorter than the video,
            # cut to the video's length, faded in over 1 s and out over the last 2 s.
            total = total_frames / FPS
            args += ["-stream_loop", "-1", "-i", str(song)]
            filters.append(
                f"[{len(items)}:a]atrim=duration={total:.3f},asetpts=PTS-STARTPTS,afade=t=in:d=1,"
                f"afade=t=out:st={max(0.0, total - 2):.3f}:d=2,volume={MUSIC_VOLUME}[aout]"
            )
            maps += ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k", "-shortest"]
        args += ["-filter_complex", ";".join(filters), *maps, "-c:v", vcodec]
        if vcodec == "libx264":
            args += ["-preset", "veryfast", "-crf", "23"]
        # The finished video replaces the old one only when complete: the old one stays until then.
        tmp_out = out.with_suffix(".tmp.mp4")
        args += ["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp_out)]
        subprocess.run(["nice", "-n", "15", *args], check=True, timeout=3600, capture_output=True)
        tmp_out.replace(out)
    return out


def run_render(conn: sqlite3.Connection, settings: Settings, story_id: str) -> str:
    """Render one requested story video and record the result. Returns the final status."""
    conn.execute("UPDATE story_renders SET status = 'running', updated_at = ? WHERE story_id = ?", (now(), story_id))
    story = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    job = conn.execute("SELECT music FROM story_renders WHERE story_id = ?", (story_id,)).fetchone()
    try:
        if story is None:
            raise ValueError("story no longer exists")
        # The song the person heard in the story, else one of the story's style; "" = silent.
        music = valid_music(settings, job["music"] if job else None) \
            or music_catalog.pick(settings.music_dir, music_style(story)) or ""
        path = render_story(conn, story, settings, music or None)
        conn.execute(
            "UPDATE story_renders SET status = 'done', path = ?, music = ?, error = NULL, updated_at = ? WHERE story_id = ?",
            (str(path), music, now(), story_id),
        )
        return "done"
    except Exception as e:
        err = e.stderr.decode(errors="replace")[-400:] if isinstance(e, subprocess.CalledProcessError) and e.stderr else str(e)
        conn.execute(
            "UPDATE story_renders SET status = 'error', error = ?, updated_at = ? WHERE story_id = ?",
            (err[:500], now(), story_id),
        )
        return "error"


def next_pending(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM story_renders WHERE status = 'pending' ORDER BY requested_at LIMIT 1").fetchone()


def run_pending_render(conn: sqlite3.Connection, settings: Settings) -> bool:
    """Render the oldest request in this process (the worker starts a separate one instead)."""
    job = next_pending(conn)
    if job is None:
        return False
    run_render(conn, settings, job["story_id"])
    return True


def queued_ahead(conn: sqlite3.Connection, story_id: str) -> int:
    """Renders that start before this one: a running one, and pending ones asked for earlier."""
    row = conn.execute("SELECT status, requested_at FROM story_renders WHERE story_id = ?", (story_id,)).fetchone()
    if row is None or row["status"] != "pending":
        return 0
    return conn.execute(
        """SELECT COUNT(*) FROM story_renders WHERE story_id != ? AND
           (status = 'running' OR (status = 'pending' AND requested_at < ?))""",
        (story_id, row["requested_at"]),
    ).fetchone()[0]
