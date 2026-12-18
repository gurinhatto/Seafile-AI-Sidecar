"""The three things the curator asks the model.

caption  one photo (with the image): a caption, labels from a fixed list, and which
         of the fast classifier's labels are wrong.
story    one story (text only, from the photos' captions): a livelier title, a
         subtitle and a short caption per slide.
person   one unnamed person (text only): a suggested album title, never a name. The
         app shows it and asks the user who this is.

Text-only prompts are fast; only captions pay for the image. Every prompt says to
use only the facts given: the model is not to guess names, ages or relationships.
"""

from __future__ import annotations

import calendar
import json
import sqlite3
from collections import Counter

from PIL import Image

from ..ai import captions
from ..config import Settings
from ..db import now
from ..indexer.thumbs import thumb_path
from ..stories.builder import story_basis
from ..taglist import label_text
from ..timeline import TAG_MIN_SCORE
from . import region
from .llm import LlmBadAnswer, LlmClient

SYSTEM = (
    "You help organise a family's private photo library. Use only the facts and images given. "
    "Never guess a person's name, age, gender, relationship or identity. Answer with one JSON object only."
)
CLIP_CANDIDATE_SCORE = 0.15


def _when(taken: str | None) -> str:
    if not taken:
        return "an unknown date"
    y, m = int(taken[:4]), int(taken[5:7])
    return f"{calendar.month_name[m]} {y}"


def _city(place: str | None) -> str:
    return (place or "").split(",")[0].strip()


def _short(text, limit: int) -> str:
    text = " ".join(str(text or "").split()).strip().strip('"“”')
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# -- caption --------------------------------------------------------------------------


def caption(conn: sqlite3.Connection, llm: LlmClient, settings: Settings, job: sqlite3.Row) -> None:
    m = conn.execute(
        "SELECT * FROM media WHERE id = ? AND user_id = ? AND status = 'indexed' AND thumb_key IS NOT NULL",
        (int(job["target"]), job["user_id"]),
    ).fetchone()
    if m is None:
        return  # deleted or not indexed any more: nothing to do
    with Image.open(thumb_path(settings.thumbs_dir, m["thumb_key"], 1024)) as im:
        img = im.convert("RGB")
    clip = [r["label"] for r in conn.execute(
        "SELECT label FROM tags WHERE media_id = ? AND score >= ? ORDER BY score DESC", (m["id"], CLIP_CANDIDATE_SCORE))]
    vocab = captions.vocabulary()
    where = f" in {_city(m['place'])}" if m["place"] else ""
    prompt = (
        region.context(settings)
        + f"This photo was taken {_when(m['taken_local'])}{where}.\n"
        + region.season(settings, m["taken_local"], [m["place"]])
        + (f"A fast classifier guessed these labels: {', '.join(clip)}.\n" if clip else "")
        + "Return compact JSON on one line with these keys:\n"
        f'"caption": one plain sentence in {settings.llm_language}, at most 20 words, saying what is in the photo; '
        "mention the weather or season only if the photo shows it.\n"
        f'"tags": at most {captions.MAX_TAGS} labels that clearly fit the photo, chosen ONLY from this list: '
        f'{", ".join(vocab)}.\n'
        + ('"wrong": only those of the classifier\'s labels above that are clearly wrong; [] if none.' if clip else "")
    )
    # The schema keeps the answer short: labels only from the lists, and few of them. (In the
    # first runs the model listed the whole vocabulary as "wrong" and was cut off mid-answer.)
    props: dict = {
        "caption": {"type": "string", "maxLength": 200},
        "tags": {"type": "array", "items": {"type": "string", "enum": vocab}, "maxItems": captions.MAX_TAGS},
    }
    if clip:
        props["wrong"] = {"type": "array", "items": {"type": "string", "enum": clip}, "maxItems": len(clip)}
    schema = {"type": "object", "properties": props, "required": list(props)}
    ans = llm.ask_json(SYSTEM, prompt, [img], temperature=0.2, max_tokens=400, schema=schema)
    text = _short(ans.get("caption"), captions.MAX_CAPTION)
    tags = captions.clean_labels(ans.get("tags"), set(vocab))
    # A cut-off answer keeps its caption and closed lists; a half-written "wrong" list is not trusted.
    wrong = [t for t in captions.clean_labels(ans.get("wrong"), set(clip)) if t not in tags]
    if not text and not tags:
        raise LlmBadAnswer("empty caption and tags")
    captions.save(conn, m["id"], job["model_version"], text, tags, wrong)


# -- story ----------------------------------------------------------------------------

KINDS = {
    "on_this_day": "photos taken on this same day in an earlier year",
    "trip": "a trip away from home",
    "event": "one day or one event",
    "person": "photos of one person over time",
    "best_of": "the best photos of a month or a year",
    "throwback": "a place not visited for a long time",
    "theme": "one kind of moment across the years",
}


def story(conn: sqlite3.Connection, llm: LlmClient, settings: Settings, job: sqlite3.Row) -> None:
    sid, _, basis = job["target"].rpartition(":")
    r = conn.execute("SELECT * FROM stories WHERE id = ? AND user_id = ?", (sid, job["user_id"])).fetchone()
    if r is None or story_basis(r) != basis:
        return  # rebuilt since it was queued; the next plan() queues the new one
    ids = [i["media_id"] for i in json.loads(r["items"])]
    marks = ",".join("?" * len(ids))
    media = conn.execute(f"SELECT id, taken_local, place FROM media WHERE id IN ({marks})", ids).fetchall()
    caps = captions.captions_for(conn, ids)
    names = [x[0] for x in conn.execute(
        f"""SELECT p.name, COUNT(*) AS n FROM faces f JOIN people p ON p.id = f.person_id
            WHERE f.media_id IN ({marks}) AND f.removed = 0 AND p.name IS NOT NULL AND p.hidden = 0
            GROUP BY p.id ORDER BY n DESC LIMIT 5""", ids)]
    labels = [label_text(x[0]).lower() for x in conn.execute(
        f"""SELECT label, COUNT(*) AS n FROM tags WHERE media_id IN ({marks}) AND score >= ?
            GROUP BY label ORDER BY n DESC LIMIT 6""", (*ids, TAG_MIN_SCORE))]
    places = [p for p, _ in Counter(_city(m["place"]) for m in media if m["place"]).most_common(3)]
    dates = sorted(m["taken_local"][:10] for m in media if m["taken_local"])
    when = dates[0] if dates and dates[0] == dates[-1] else (f"{dates[0]} to {dates[-1]}" if dates else "unknown")
    lines = "\n".join(f"[{i}] {caps[i]}" for i in ids if i in caps)
    prompt = (
        region.context(settings)
        + region.season(settings, dates[0] if dates else None, [m["place"] for m in media])
        + f"Write the title for a short slideshow of personal photos: {KINDS.get(r['type'], 'a collection')}.\n"
        f"Current title: {r['title']}. Current subtitle: {r['subtitle'] or 'none'}.\n"
        f"Dates: {when}. Places: {', '.join(places) or 'unknown'}. "
        f"People named by the owner: {', '.join(names) or 'none'}. Things seen: {', '.join(labels) or 'unknown'}.\n"
        + (f"What the photos show:\n{lines}\n" if lines else "")
        + f"Return JSON in {settings.llm_language}:\n"
        '"title": a warm, specific title of at most 6 words (no quotes, no emoji, no hashtags);\n'
        '"subtitle": at most 8 words, for example the place and the date;\n'
        '"captions": an object from the photo number in brackets to a caption of at most 10 words, '
        "only for the photos listed above.\n"
        "Keep the people's names exactly as given; do not invent places, names or events. "
        "A season or the weather in the title must fit the dates and places above."
    )
    ans = llm.ask_json(SYSTEM, prompt, temperature=0.8, max_tokens=600)
    title = _short(ans.get("title"), 60)
    if not title:
        raise LlmBadAnswer("no title")
    subtitle = _short(ans.get("subtitle"), 80) or None
    slide = {}
    if isinstance(ans.get("captions"), dict):
        for k, v in ans["captions"].items():
            try:
                mid = int(str(k).strip("[] "))
            except ValueError:
                continue
            if mid in caps and _short(v, 90):
                slide[str(mid)] = _short(v, 90)
    conn.execute(
        """INSERT INTO story_ai (story_id, user_id, basis, model_version, title, subtitle, captions, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(story_id) DO UPDATE SET basis = excluded.basis, model_version = excluded.model_version,
             title = excluded.title, subtitle = excluded.subtitle, captions = excluded.captions,
             updated_at = excluded.updated_at""",
        (sid, job["user_id"], basis, job["model_version"], title, subtitle, json.dumps(slide), now()),
    )


# -- person -----------------------------------------------------------------------------


def person(conn: sqlite3.Connection, llm: LlmClient, settings: Settings, job: sqlite3.Row) -> None:
    pid = int(job["target"].split(":")[0])
    p = conn.execute("SELECT * FROM people WHERE id = ? AND user_id = ?", (pid, job["user_id"])).fetchone()
    if p is None or p["name"]:
        return  # gone, or named by the user in the meantime: their name is the title
    ids = [x[0] for x in conn.execute(
        """SELECT f.media_id FROM faces f WHERE f.person_id = ? AND f.removed = 0
           GROUP BY f.media_id ORDER BY MAX(f.w * f.h) DESC""", (pid,))]
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    media = conn.execute(f"SELECT taken_local, place FROM media WHERE id IN ({marks})", ids).fetchall()
    caps = captions.captions_for(conn, ids[:200])
    sample = [caps[i] for i in ids if i in caps][:25]
    labels = [label_text(x[0]).lower() for x in conn.execute(
        f"""SELECT label, COUNT(*) AS n FROM tags WHERE media_id IN ({marks}) AND score >= ?
            GROUP BY label ORDER BY n DESC LIMIT 6""", (*ids, TAG_MIN_SCORE))]
    places = [x for x, _ in Counter(_city(m["place"]) for m in media if m["place"]).most_common(3)]
    years = sorted({m["taken_local"][:4] for m in media if m["taken_local"]})
    with_names = [x[0] for x in conn.execute(
        f"""SELECT p.name, COUNT(*) AS n FROM faces f JOIN people p ON p.id = f.person_id
            WHERE f.media_id IN ({marks}) AND f.person_id != ? AND f.removed = 0 AND p.name IS NOT NULL
            GROUP BY p.id ORDER BY n DESC LIMIT 3""", (*ids, pid))]
    span = (years[0] if len(years) == 1 else f"{years[0]} to {years[-1]}") if years else "unknown"
    prompt = (
        region.context(settings)
        + f"An album holds {len(ids)} photos of one person whose name we do not know yet.\n"
        f"Years: {span}. Places: {', '.join(places) or 'unknown'}. Things seen: {', '.join(labels) or 'unknown'}. "
        f"Often photographed with: {', '.join(with_names) or 'nobody named yet'}.\n"
        + ("Some of the photos:\n" + "\n".join(f"- {c}" for c in sample) + "\n" if sample else "")
        + f"Suggest a warm album title in {settings.llm_language} of 2 to 5 words that fits these photos, "
        'for example "Beach days and birthdays". Do not use or guess a name, age, gender or relationship. '
        'Return JSON: {"title": "..."}'
    )
    ans = llm.ask_json(SYSTEM, prompt, temperature=0.7, max_tokens=80)
    title = _short(ans.get("title"), 50)
    if not title:
        raise LlmBadAnswer("no title")
    conn.execute("UPDATE people SET album_title = ?, album_title_version = ? WHERE id = ? AND user_id = ? AND name IS NULL",
                 (title, job["model_version"], pid, job["user_id"]))


TASKS = {"caption": caption, "story": story, "person": person}
