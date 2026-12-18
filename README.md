# Seafile AI Photos: Memories service (the sidecar)

A small backend that runs next to a self-hosted Seafile on the Orange Pi 4 Pro.
It indexes photos and videos, runs the AI models on the Pi's CPU, and exposes the
photo API that powers the OneDrive-style mobile app: timeline, On this day,
months and years, places, search by meaning, people and stories.

Built from the Notion page *Seafile AI Photos: Project Guide* (Phases 1 to 4 and 6;
Phase 0 is Pi setup, and Phase 5, the NPU, has a switch that falls back to the CPU).

```
Phone app --HTTPS--> Seafile's Caddy (seafile-caddy)
                      |-- /            -> Seafile (unchanged)
                      |-- /memories/*  -> api (FastAPI)  --+-- SQLite (WAL): metadata, vectors, people
                                          worker ----------+-- cache/: thumbnails, story videos
```

- Seafile stays the source of truth. The service only reads files through the
  Seafile web API and never writes to Seafile.
- No accounts of its own: users sign in with their Seafile username and password
  (plus the 2FA code) and the service uses the Seafile token.

## Layout

| Path | What |
| --- | --- |
| `memories/auth.py`, `seafile.py`, `crypto.py` | Seafile-token login, token check (cached for 5 min), encrypted token storage |
| `memories/indexer/` | Crawler (change detection by head commit, size and mtime), metadata and date rules, thumbnails, offline places |
| `memories/timeline.py` | Timeline (keyset paging, bursts), On this day, years, months, days, places |
| `memories/ai/` | MobileCLIP search and tags, SCRFD + ArcFace faces, HDBSCAN people, LAION aesthetic scores, PP-OCR text, the job queue |
| `memories/stories/` | Story finders (On this day by year, by month and across the years, trip, event, person, best of, week and month highlights, a daily shuffle, throwback, theme, and fillers for small libraries), best-photo picking, ffmpeg video |
| `memories/api/` | HTTP routes under `/memories/v1` |
| `memories/worker.py` | Background loop: crawl, index, AI, nightly tasks, renders |
| `memories/curator/` | Optional language-model service: its queue, guard (window, CPU, memory, heat) and tasks |
| `memories/ops.py` | `/health`, backups, alerts |
| `memories/admin.py`, `admin_actions.py`, `api/routes_admin.py`, `api/admin/` | The admin console: monitoring, queues, photos, stories, tasks |
| `memories/importer.py` | OneDrive import (rclone download, Seafile API upload), run by the worker |
| `migrations/` | Alembic migrations (the schema) |
| `compose.yml`, `Dockerfile` | Deployment next to Seafile 12 Docker (reuses its Caddy) |
| `scripts/tls_setup.sh` | HTTPS on the Pi's Tailscale name through Seafile's Caddy |
| `deploy/Caddyfile` | Only for a hand-written Caddyfile setup instead of Seafile's caddy-docker-proxy |
| `scripts/` | GeoNames download, model download, backup, benchmark |

## Deploy on the Pi

Do Phase 0 first: check storage health, set up Docker and Tailscale, and know your Seafile version.

```bash
sudo mkdir -p /opt/memories && sudo chown $USER /opt/memories
cp -r . /opt/memories && cd /opt/memories
cp .env.example .env && chmod 600 .env      # then fill it in
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"  # -> MEMORIES_SECRET_KEY

source .env                                      # MEMORIES_DIR (see "Storage" below)
./scripts/download_geonames.sh "${MEMORIES_DIR:-.}/data/geonames"   # offline place names (Phase 1)
./scripts/fetch_models.sh "${MEMORIES_DIR:-.}/models"               # AI models (Phase 3), read the licences

docker network ls | grep seafile-net             # must exist (created by Seafile's compose)
lscpu -e                                         # find the fast cores, fix cpuset in compose.yml
docker compose up -d --build
curl -s https://YOUR-SEAFILE-HOST/memories/v1/health | python3 -m json.tool
```

The `api` container joins `seafile-net` and carries Caddy labels, so Seafile's
existing Caddy (caddy-docker-proxy) adds the `/memories/*` route by itself. Nothing in
the Seafile compose files changes. `SEAFILE_SERVER_HOSTNAME` and `SEAFILE_SERVER_PROTOCOL`
must match Seafile's `.env` exactly.

Important settings in `.env`:

- `SEAFILE_URL` must be the address the phone uses and match Seafile's `SERVICE_URL`.
  Download links from Seafile start with it, and the worker rewrites them to
  `SEAFILE_INTERNAL_URL` to download from inside Docker.
- `DEFAULT_TZ`: your home time zone. It is used for videos that only store UTC and
  for files that have no date except their mtime.
- Without model files the service still works (Phases 1 and 2); the AI stages switch
  on when the models appear and the containers restart. When a stage switches on, the
  worker queues it for every photo already indexed.
- The aesthetic stage (LAION predictor on CLIP ViT-B/32, 89 MB) is optional. It only
  changes which photos stories pick; without it they use sharpness, light and a CLIP prompt.
- Text in photos (PP-OCR, optional, 10 MB, Latin script: Portuguese, English and 30 more) makes
  receipts, documents and signs searchable: `/search` lists photos that show every word first,
  and `/media/{id}` returns the `text`. About 0.2 s for a photo without text on a desktop CPU;
  slower on the Pi, and longer for pages full of text.
- Recycle bin: the apps delete by moving items into `/.orangedrive-trash/<epoch ms>~<folder>/`.
  Nothing in it is indexed, so a trashed item leaves the timeline, albums, tags, places,
  search and file counts, and comes back with its people and tags when moved back. When a
  trashed photo had an exact copy, the copy becomes the visible photo. `TRASH_PURGE_DAYS=30`
  also deletes expired bin folders nightly; it is off by default because it is the only
  write the service makes to Seafile (the apps purge the bin themselves on start-up).
- Text inside documents is read by the worker only when the Pi is idle, newest first, up to
  `DOC_TEXT_MAX_MB` (25 MB; 0 turns it off). Old .doc/.xls/.ppt files are skipped.
- Stories: a day with 5 or more photos gets a "Today" or "Yesterday" story unless an
  event or trip already covers it. New photos for a day's stories rebuild them on the next
  request instead of waiting for the 6-hour refresh.
- Highlights: "Your week's highlights" (the last 7 days, from 3 or more days) and
  "Highlights of December" (this month so far, when it reaches back past the last week).
- Shuffle: one shuffle story a day, taking turns between this month, this year and all your
  photos (20 or more good photos needed). The mix stays the same all day and changes the next.

### Storage: files on the HDD, the service on the SSD

| Disk | What | Set in |
| --- | --- | --- |
| HDD (2 TB) | Seafile's files: the whole Seafile volume (libraries, version history, Seafile's logs) | Seafile's `.env`: `SEAFILE_VOLUME` |
| HDD | Nightly backups of the Memories database | this `.env`: `BACKUP_PATH` |
| SSD (500 GB) | Seafile's database (MariaDB) | Seafile's `.env`: `SEAFILE_MYSQL_VOLUME` |
| SSD | One folder with `data/` (SQLite), `cache/` (thumbnails, face crops, story videos), `models/` and `ollama/`: about 25-35 GB for 100,000 photos | this `.env`: `MEMORIES_DIR` |

Keep `MEMORIES_DIR` outside the versioned deploy folders (`/opt/seafile/vX`): every new
version then uses the same database, thumbnails and model. Unset, it is the folder of
compose.yml, as before. To move an existing install once:

```bash
sudo mkdir -p /mnt/ssd/memories /mnt/hdd/backup/memories
sudo ./scripts/move_storage.sh /mnt/ssd/memories   # stops the services, copies, deletes nothing
# then in .env: MEMORIES_DIR=/mnt/ssd/memories and BACKUP_PATH=/mnt/hdd/backup/memories
docker compose --profile llm up -d
```

Check the app (people names, stories) before deleting the old `data/`, `cache/`, `models/`
and `ollama/` next to compose.yml. A `MEMORIES_DIR` without `data/memories.db` starts an
empty database and indexes everything again, so never switch it without copying.

Moving Seafile's files to the HDD is done in Seafile's own folder: stop Seafile
(`docker compose down` there), copy the volume (`sudo rsync -aH --info=progress2
/opt/seafile-data/ /mnt/hdd/seafile-data/`), set `SEAFILE_VOLUME=/mnt/hdd/seafile-data` in
Seafile's `.env`, start it again, and check a few libraries before deleting the old copy.
Mount both disks by UUID in `/etc/fstab` (with `nofail`) so they come back after a reboot
under the same paths.

### Optional: the curator (Qwen-VL)

A local vision language model makes tags and stories better. It is slow on a Pi, so it
runs as its own pair of containers, at night, in small batches:

```bash
docker compose --profile llm up -d
docker compose logs -f curator     # downloading the model / working / resting / hibernating / sleeping
```

On its first start the curator downloads `LLM_MODEL` (qwen3-vl:4b-instruct, about 3.3 GB; not plain `qwen3-vl:4b`, which is the "thinking" build and reasons at length before every answer) into
`./ollama`, with the progress in its log and in `/status`. It is kept there through
restarts; changing `LLM_MODEL` downloads the new one. `LLM_AUTO_PULL=0` turns this off
(then `docker compose exec llm ollama pull <model>` by hand).

What it does, in this order:
1. **Captions** the photos in today's and tomorrow's stories and a few photos of each
   unnamed person, then every other photo, nicest first. The caption is searchable, the
   model adds labels from a fixed list (wedding, concert, hiking, ...) and drops the fast
   classifier's wrong ones. Its checks survive a CLIP re-run.
2. **Story titles**: a livelier title, subtitle and one caption per slide, from the photos'
   captions, places, dates and the names you gave. A story rebuilt with other photos
   falls back to its plain title until the curator writes a new one.
3. **Albums per person**: every person with 5 or more photos is an album (`person:N`).
   Until you name them, the curator suggests an album title (never a name) and the
   app asks "Who is this?" (`ask_name`).

Seasons and weather follow `LLM_HOME` (Mozambique): every prompt says the hot rainy
season (summer) runs November to March and the cool dry season (a mild winter, no snow)
May to August, and names the season of the photos' month ("In Mozambique, December is
the hot rainy season: Christmas, New Year and the long school holidays in the heat").
Photos whose place is in another country get that country's season instead. Captions
mention weather only when the photo shows it. Language: `LLM_LANGUAGE` (English, or
e.g. Portuguese).

When it runs: inside `LLM_WINDOW` (01:00-06:30), batches of `LLM_BATCH_SIZE` (4) with
`LLM_BATCH_PAUSE` (20 s) between them. Before every job it measures the whole board; at
`LLM_MAX_CPU` (80%), under `LLM_MIN_FREE_MB` free memory, or at `LLM_MAX_TEMP_C`, it
hibernates for `LLM_HIBERNATE_SECONDS` and looks again.

By day (outside the window) it also works, at a lower priority, while the Pi is idle
(`LLM_IDLE=1`, the default; 0 turns it off):

| | Night (`LLM_WINDOW`) | Day, Pi idle |
| --- | --- | --- |
| Starts when | the window opens | the board stayed under `LLM_IDLE_MAX_CPU` (25%) for `LLM_IDLE_AFTER` (600 s) |
| Stops at | `LLM_MAX_CPU` (80%) | `LLM_IDLE_MAX_CPU` (25%); the idle wait starts over |
| Jobs per batch | `LLM_BATCH_SIZE` (4) | `LLM_IDLE_BATCH_SIZE` (1) |
| Rest between batches | `LLM_BATCH_PAUSE` (20 s) | `LLM_IDLE_BATCH_PAUSE` (180 s) |
| Threads | `LLM_THREADS` (6) | `LLM_IDLE_THREADS` (0: the same) |

The board is measured between jobs, so a job already running (a few minutes per photo)
finishes first. The model server also has a low CPU share (`cpu_shares: 256`): when
Seafile and the model want the same cores, Seafile gets four times as much. A different
`LLM_IDLE_THREADS` makes Ollama reload the model when the mode changes (a minute or so).
`GET /status` shows the `mode` (night or idle) in `curator`.

The model server unloads the model after 10 idle minutes, so the RAM comes back when
the curator stops; it has `mem_limit: 6g` and a
high OOM score, so if memory ever runs out the kernel kills it, never MariaDB.
The model server runs on cores 2-7 with `LLM_THREADS=6`; keep the two equal. Without
`LLM_THREADS` Ollama starts one thread per core of the whole board, and the threads it
cannot run slow the rest down about tenfold.
Check the license of the model you pull (Qwen3-VL 2B/4B/8B: Apache-2.0).

The first sign-in starts indexing: the worker crawls every 10 minutes, or right away
after `POST /memories/v1/crawl`.

## API (all under `/memories/v1`, all need `Authorization: Token <seafile token>`)

Shapes follow the app's contract (`docs/API_CONTRACT.md` in Seafile-Photo-Apps). A media
object has `id, name, path, repo_id, kind, taken_local, date_source, width, height, place,
lat, lon, camera, tags` plus thumbnail links.

| Endpoint | Returns |
| --- | --- |
| `POST /auth/login` | `{server?, username, password, otp?}` gives `{token, email, name}`. If 2FA is on and no code was sent: 401 `otp_required` |
| `POST /auth/logout` | Forgets the stored token |
| `GET /auth/me`, `GET /status` | Who am I, and indexing progress, libraries, `needs_login`, `curator` (state and queue), `music` (`{tracks, updated}`) |
| `POST /crawl` | Crawl my libraries now |
| `GET /timeline?cursor=&limit=` | `{items, days, next_cursor}`: newest first, bursts stacked, keyset cursor |
| `GET /on-this-day?date=` | `{years: {"2024": [Media]}, months: {"2026-11": [Media]}}`: earlier years (±3 days if empty, 29 Feb on 28 Feb, small years skipped) and the same day of each of the last 11 months (3 photos or more) |
| `GET /years`, `/months?year=`, `/days?month=` | Counts and cover photos |
| `GET /places` | Map view: `name`, `lat`, `lon`, `count`, `cover` (media object) |
| `GET /albums`, `GET /albums/{id}/items` | Automatic albums `person:N`, `place:X`, `tag:x`, `year:N` in groups People, Places, Things, Years. A person album has `ask_name` until it has a name |
| `GET /media/{id}` | Metadata, tags, faces, `text` (OCR), `caption` (curator). `date_is_guess` is true when the date came from the filename or mtime |
| `GET /media/{id}/thumb?size=256\|1024` | WebP thumbnail (served from disk by Caddy) |
| `GET /media/{id}/original` | 302 to Seafile's download link |
| `GET /search?q=&year=&place=&person=&kind=&tag=` | A tag (a chip) returns exactly that tag's photos; places, years and months match directly; anything else is searched by meaning (by words without models) |
| `GET /cleanup?favourites=` | Clean up groups: `duplicates` (with `duplicate_of`), `blurry`, `low_quality` (bottom 5% aesthetic, never favourites), `screenshots`; each with `count`, `bytes`, up to 4 `preview` media. Empty groups are left out; nothing is deleted by the server |
| `GET /cleanup/{group}?cursor=&limit=200` | One group's photos, best candidates first; 404 for an unknown group |
| `GET /best?year=&limit=120` | `{years, year, items}`: a year's best photos ranked like the "Best of" story, at most 4 a day, no screenshots, documents, duplicates or blurry photos |
| `GET /suggestions?view=&favourites=` | "Picked for you" cards for the 12 app views; `[]` hides the row |
| `GET /files/recent`, `/files/counts` | Files area: recently changed files; `{video, document, other}` |
| `GET /files?type=&sub=&cursor=`, `/files/search?q=` | Files of one type, paged; search by name and folder, then by text inside documents (PDF, docx, xlsx, pptx, OpenDocument, txt, md, csv, rtf), with a `snippet` |
| `GET /tags?limit=24` | `{items: [{id, label, count, cover}]}`: the app's Gallery chips and Search suggestions. Labels with a score of at least 0.5 on 3 or more photos, synonyms merged, refreshed by the worker after indexing |
| `GET /tags/{id}/items?cursor=&limit=` | Photos with one tag, newest first; 404 for an unknown tag |
| `GET /people`, `PATCH /people/{id}` | List with `album_title`, `suggested_title`, `ask_name`; rename, hide, `merge_into` another person, or `skip_naming` ("not now") |
| `GET /people/naming?limit=3` | Unnamed people worth a name, most photos first: the app's "Who is this?" prompts |
| `GET /people/{id}/media` | A person's photos |
| `DELETE /people/{id}/faces/{face}`, `POST /people/{id}/reject {face_ids, media_ids}` | "Not this person" for one face, or several faces or whole photos. Remembered for that person only: the face may move to the next most similar person at once (`moved_to`), and is a counter-example for new faces |
| `POST /people/{id}/move {face_ids, media_ids, to \| name}` | "These are someone else": faces or whole photos leave this person's album for another person (`to`), or for a new one (`name`, or neither). Both answers are remembered, and the two people are never suggested for merging. Returns `{moved, face_ids, person, to}` |
| `POST /people/{id}/faces {face_ids}` | "Yes, this is them" or "this is actually them": the faces join the person for good |
| `GET /people/{id}/candidates` | "Is this them?": unassigned faces that look like the person, with the feedback applied |
| `GET /people/merge-suggestions`, `POST /people/{id}/distinct {other}` | "Are these the same person?" pairs; merge with `PATCH merge_into`, or mark them different (never asked again) |
| Old person ids | A person deleted by a merge or a re-clustering (unnamed, faces moved to someone else) keeps working for 30 days: every `/people/{id}/...` call and `/albums/person:{id}/items` act on the person who now has those faces, and `PATCH` returns that person, so the app can see the id changed. A merge answered twice is a 200 with no change. Ids of deleted people are never given to new people |
| `GET /faces/{id}/thumb` | Face crop |
| `GET /stories?date=`, `GET /stories/{id}` | Stories as data: `{id, type, title, items: [{media_id, duration, caption}], cover}`. Types: on_this_day, trip, event, person, best_of, throwback, theme. Title and captions come from the curator when it has written them |
| `GET /shuffle?scope=month\|year\|all&month=YYYY-MM&year=&limit=30&seed=` | `{scope, seed, total, items}`: a random mix of good photos (no screenshots, documents, blurry photos or near-identical shots). The same seed gives the same mix; without one each call is new |
| `POST /stories/{id}/hide` | Dismiss a story, or with `{media_id}` one photo from all stories |
| `POST /stories/{id}/render {music?, redo?}`, `GET /stories/{id}/video` | Optional 1080x1920 H.264 video with the story's song (AAC, looped to the video's length, faded in and out). `music` is the catalog id of the song heard in the story; left out (or unknown), the worker picks a song of the story's style (trip: journey, event: celebrate, person: people, best of: best, on this day and throwback: memory, theme: calm, the shuffles: playful, summer, party). No music on the server: a silent video. A finished video is kept unless `redo` is true and the song changed, or it was silent and songs exist now; the old file is replaced only when the new one is complete. The worker starts a request at once, however busy the Pi is, as its own low-priority process (one at a time; indexing goes on). Until it is ready the video answers 202 `{status: pending\|running, queued}` (`queued`: renders that start before it), 409 on error |
| `GET /music/catalog` | Story music: `catalog.json` as the worker wrote it (`{updated, tracks: [{id, style, title, artist, license, license_url, source, seconds, bytes, added}]}`), `{"tracks": []}` before the first run. `Cache-Control: no-cache` |
| `GET /music/{id}.mp3` | One clip, `audio/mpeg`. The id must match `^[a-z0-9]+-[0-9a-f]{8}$`; anything else, or a missing file, is 404 |
| `GET /health` (no auth) | Database, Seafile, worker, queue, disk, CPU temperature |

Interactive docs: `/memories/v1/docs`.

## Story music

The apps play a song under each story. Once a week, in the nightly window
(`NIGHTLY_HOUR` to 4 hours later), the worker starts `python -m memories.music.fetch`
as a separate low-priority process: it finds instrumental tracks on archive.org that are
**CC0 or plain CC BY** (no NC, ND or SA), cuts a 2-minute clip of each with ffmpeg
(fade in and out, even loudness, 96 kbps) and adds it to `MUSIC_DIR`
(default `$DATA_DIR/music`, so on the SSD with `MEMORIES_DIR`). It adds up to
`MUSIC_PER_STYLE` (3) tracks to each of the 31 styles per run, 5 on the first run,
until a style has `MUSIC_MAX_PER_STYLE` (10): about 4 weeks and 450 MB in all. The
apps check the catalog at most weekly and ask before downloading anything.
`MUSIC_ENABLED=0` turns it off. The worker container needs outbound access to
`archive.org` and `*.archive.org`.

A track is never changed once listed: phones tell tracks apart by id. Review the first
runs (`catalog.json`, and listen) and take out unfit ones (vocals, wrong mood) **before**
phones download them. A removed item is never picked again:

```bash
docker compose exec worker python -m memories.music.fetch --dir /opt/memories/data/music --reject jazzy-1a2b3c4d
```

A first try by hand, one style, one track:

```bash
docker compose exec worker python -m memories.music.fetch --dir /opt/memories/data/music --per-style 1 --styles jazzy
```

Credit: CC BY needs it. The apps show "title · artist · licence" while a song plays, and
the catalog keeps the source link.

## Admin console

`https://<your server>/memories/admin/` is a web console for everything the backend does.
It is off until you name the admin accounts in `.env`:

```
ADMIN_EMAILS=you@example.com        # comma-separated Seafile accounts; empty = the console is off (404)
ADMIN_CONTENT_ALL=0                 # 1 = admins also see other users' photos, captions and stories
```

Sign in with the Seafile account (two-factor codes work). The token stays in that browser
tab only. The page loads nothing from outside, allows no inline code (strict CSP), and
cannot be framed.

| Page | What you can do |
| --- | --- |
| Dashboard | Health of the worker, curator, model server, API and Seafile; CPU, memory, heat, disks; items per minute; latest failures |
| Worker jobs | Filter by state, step, user or photo; move jobs to the top or bottom, retry, skip |
| Curator jobs | The batch in progress; plan now; **pause** (until resumed, or for 1 hour to a week) and **resume**; move, set priority (0 to 3), retry, skip. Changes apply from the next batch. Pausing lets a running job finish, then asks Ollama to unload the model so its memory is free; the containers keep running |
| Story videos | The video queue; retry failed videos, cancel waiting ones |
| Photos and results | Every photo with its caption, tags and people; open one to see face boxes, CLIP tags, OCR text, the caption with added and rejected tags, its jobs, and run any step again |
| Upcoming stories | The stories for today and the coming days; hide or show, ask for a new title, rebuild |
| OneDrive import | Connect OneDrive and move it into a library in batches (see below) |
| Tasks | Ask the worker to look for new files, rebuild stories, regroup faces, back up, or fetch music now |
| Model server, API, Users | Models in memory and installed, curator pace; API calls, routes and problems; users and their sign-in state |
| Settings | The settings the API sees; secrets show only whether they are set |

Queues show every user's jobs (ids and states). Photos, names, captions, text and stories
show only the admin's own account unless `ADMIN_CONTENT_ALL=1`. Running jobs are never
changed. Running faces again on a photo forgets the people fixes made on it; the page warns
first. Every action is logged with the admin's user id.

### Installing the console as an app

The console is an installable web app (PWA): **Install app** (blue, top right and on the
sign-in card) adds it to the desktop, the dock or the phone's home screen, where it opens
in its own window. Chrome and Edge show their install dialog; Safari on iPhone and iPad
installs through Share → Add to Home Screen, and the button says so.

Browsers install only from an `https://` address (or localhost). Over plain
`http://<pi>.ts.net` the button explains this instead: turn on HTTPS first (Tailscale
HTTPS certificates through Caddy). The service worker keeps a copy of the console's own
files so it opens when the Pi cannot be reached; it never stores API answers or the
token. Each window still asks you to sign in, as a browser tab does.

## Moving photos from OneDrive

Admin console → **OneDrive import**. rclone copies from OneDrive to a staging folder on the
big disk; the worker uploads into your own Seafile library through the Seafile API. Nothing
is deleted from OneDrive.

1. In `.env`: `IMPORT_PATH=/mnt/hdd/onedrive-import` (the big disk), then recreate the
   containers. `IMPORT_SAME_DISK=1` (default) when that is Seafile's disk too, and
   `IMPORT_RESERVE_GB=20` space always left free.
2. **Connect**: on a computer with a browser, install rclone and run `rclone authorize
   "onedrive"`; paste what it prints between the arrows into the page. The login is checked
   with Microsoft and kept encrypted with `MEMORIES_SECRET_KEY`.
3. **Start**: pick the OneDrive folder, the library (or a new one), the folder inside it,
   the batch size (100 GB by default), an optional speed limit, and whether to wait for
   indexing after each batch.

Each batch:

| Step | What happens |
| --- | --- |
| Space check | Needs the batch twice (download + Seafile's copy) plus the reserve free; otherwise it pauses and says how much is missing |
| Download | `rclone copy`, which checks every file against OneDrive's QuickXorHash; then `rclone check` again |
| Upload | Each file into the library with its OneDrive modified date (`last_modify`), `IMPORT_UPLOADS` (4) at a time; the first file into a new folder goes alone. A file already there with the same size is not sent again, one with another size is never replaced |
| Verify | Reads the library back: every size and every date |
| Clean up | Deletes the staging copy |
| Index | Asks for a scan and waits until the photo service has indexed the batch |

The page shows the progress (speed, time left), every batch, failed files and a log, and
can pause, pause after the current batch, resume, retry or skip failed files, and cancel.
It survives restarts: the worker starts the import again where it stopped. If Seafile does
not keep the dates, it stops after the first file and asks before going on.

The Personal Vault ("Cofre Pessoal" in Portuguese, and its names in a few other languages) is always left out (OneDrive keeps it locked to apps). If OneDrive
refuses to list other folders, which happens with shortcuts to shared folders whose owner
removed or unshared them ("ObjectHandle is Invalid"), the import pauses before copying
anything and names those folders. **Leave these folders out** lists OneDrive again without
them. Nothing is left out without being asked.

While an import lists or copies, the curator rests (`LLM_WAIT_FOR_IMPORT=1`), so Seafile has
the CPU; a paused import does not hold it back. The model server itself stays loaded: for
the most speed, `docker compose stop curator llm` during the move.

Kept: everything inside the files (EXIF and video dates, GPS, camera) byte for byte, and each
file's modified date. Not carried over: OneDrive albums, its people and tags, and edits saved
only in OneDrive's photo viewer.

## Operations (Phase 6)

- **Backups**: the worker writes `memories-YYYY-MM-DD.db` to `BACKUP_PATH` every night
  and keeps 14 days. People names, merges and dismissed stories exist only there, so
  put backups on another disk than `MEMORIES_DIR` (the HDD when the service is on the SSD). `scripts/backup.sh` does the same from cron. Test a restore once.
- **Re-login**: if Seafile rejects a stored token (401), the token is deleted, the user
  is marked `needs_login` and their indexing pauses until they sign in again.
- **Seafile down**: tokens seen before still work from the local data, and responses
  carry `X-Seafile-Unreachable: 1`.
- **Disk full**: indexing pauses below `MIN_FREE_DISK_GB`. Alerts go to the log and to
  `ALERT_WEBHOOK_URL` when the disk is over 85% or jobs are stuck.
- **Restarts**: jobs left running go back to pending; finished work never repeats.
- Tokens and passwords are never logged; access logs are off.

### HTTPS on the Tailscale name

`sudo ./scripts/tls_setup.sh` turns on https://<pi>.<tailnet>.ts.net for Seafile, the apps
and the admin console, with a Let's Encrypt certificate that renews by itself. First, in the
Tailscale admin console (DNS page), turn on MagicDNS and **HTTPS Certificates**.

The script finds Seafile's compose folder from the `seafile-caddy` container and checks that
`SEAFILE_SERVER_HOSTNAME` is this machine's Tailscale name. Seafile's site address is the `caddy:`
label in Seafile's own `seafile-server.yml`, which the script reads but never edits: it must
be `${SEAFILE_SERVER_PROTOCOL:-http}://${SEAFILE_SERVER_HOSTNAME}` as Seafile ships it (or
typed out as https); a typed-out `http://` address stops the script before any change, with
the line to fix. After the restart it checks that every container's `caddy` label is https. It then asks Tailscale for the
certificate once (which shows whether HTTPS is on) and adds `caddy-tailscale.yml` to
Seafile's `COMPOSE_FILE`. That file mounts `/var/run/tailscale/tailscaled.sock` into Caddy,
which then gets and renews the certificate itself. The script sets
`SEAFILE_SERVER_PROTOCOL=https` in both `.env` files and `SEAFILE_URL=https://...` in this
one, recreates the containers, and checks the address with certificate checking on.
`--dry-run` shows the changes first, `--undo` goes back to http, and every `.env` it changes
is copied to `.env.bak-<date>` first.

Afterwards, change the server to `https://...` in the phone apps and the Seafile clients;
plain http is redirected. Uploads still go to Seafile directly (`SEAFILE_INTERNAL_URL`).
The certificate's name appears in the public certificate logs.

### Firewall

`sudo ./scripts/firewall.sh` sets up UFW on the Pi: incoming traffic is refused except SSH
from the home network, everything over Tailscale, and Seafile (Caddy, 80/443) for the
group chosen with `--web`. It is safe to run again, and switching `--web` removes the
old rules.

| `--web` | Seafile and the apps reachable from |
| --- | --- |
| `lan` (default) | the home network and Tailscale |
| `tailscale` | Tailscale only |
| `public` | anywhere (when the router forwards 80/443) |

Docker's published ports skip UFW's rules, so the `--web` choice is also written to the
`DOCKER-USER` chain (a marked block at the end of `/etc/ufw/after.rules`), which Docker
obeys. The memories containers publish no ports of their own: only Seafile's Caddy does.
The script also installs fail2ban for SSH (an hour's ban after 5 failed logins; `--no-fail2ban`
skips it). `--ssh-keys-only` turns off SSH passwords, but only once your user has a key in
`~/.ssh/authorized_keys`. Try `--dry-run` first. After running it, log in from a second
terminal before closing the first; if that fails, `sudo ufw disable`.

### Known vulnerabilities

`sudo ./scripts/security_check.sh` checks the host's packages and the image of every
running container (Seafile, MariaDB, Caddy, Ollama, memories) with Trivy, which runs from
its own image so nothing is installed on the Pi. It also runs pip-audit on the memories
image. It exits 1 when something has a fix available, and prints the command that applies
it. Findings with no fix released yet are counted but do not fail. Run it monthly, or
after `docker compose pull`. Findings checked and found not to apply are listed, with the
reason, in `.trivyignore.yaml`.

The memories image is built on Debian 13 with `apt-get upgrade`, so a rebuild
(`docker compose build --pull`) picks up every Debian security fix released so far.

## Phase 3 step 0: benchmark first

```bash
docker compose run --rm --entrypoint python worker scripts/benchmark.py /path/to/50-photos --library 40000
```

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The tests use a fake Seafile and cover login (2FA, rate limit, revoked tokens,
Seafile down), crawl and index (encrypted libraries skipped, change detection,
renames, duplicates), **user A can never read user B's media**, On this day rules,
paging, people clustering and fixes, search, and stories.

## Not done yet

- Scanned PDFs without a text layer are not searchable by content (OCR reads photos, not PDFs).
- "Often opened" file picks: Seafile does not tell the service what you open, so those cards use recently changed files.
- SSO login (Shibboleth/OAuth): the guide leaves it for later; check the endpoints on your Seafile version.
- NPU (Phase 5): `ACCEL=npu` only logs a warning and uses the CPU until a vendor backend is added.
- Check on your Seafile version: `head_commit_id` in `/api2/repos/` (the crawler falls back
  to the library's mtime and size) and the recursive directory listing (falls back to walking folders).
