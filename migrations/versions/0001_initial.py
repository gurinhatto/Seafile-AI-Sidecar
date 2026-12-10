"""Initial schema: users, media index, AI results, people, stories.

Revision ID: 0001
Revises:
Create Date: 2026-12-10
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATEMENTS = [
    # Users: no passwords, only the Seafile identity and an encrypted token.
    """
    CREATE TABLE users (
      id INTEGER PRIMARY KEY,
      email TEXT UNIQUE NOT NULL,          -- from Seafile account info
      name TEXT,
      token_enc BLOB,                      -- Fernet-encrypted Seafile token
      token_hash TEXT,                     -- sha256 of the token, for offline validation
      needs_login INTEGER NOT NULL DEFAULT 0,
      home_lat REAL, home_lon REAL,        -- computed for trip detection
      created_at INTEGER NOT NULL,
      last_seen INTEGER
    )
    """,
    "CREATE INDEX users_token_hash ON users (token_hash)",
    # Libraries seen by the crawler, for change detection.
    """
    CREATE TABLE repos (
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      repo_id TEXT NOT NULL,
      name TEXT,
      encrypted INTEGER NOT NULL DEFAULT 0,
      head_commit TEXT,                    -- last head commit (or mtime) we fully crawled
      last_crawl INTEGER,
      PRIMARY KEY (user_id, repo_id)
    )
    """,
    """
    CREATE TABLE media (
      id INTEGER PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      repo_id TEXT NOT NULL,
      path TEXT NOT NULL,
      kind TEXT NOT NULL,                  -- photo | video
      size INTEGER, mtime INTEGER,
      content_hash TEXT,
      taken_local TEXT,                    -- 2024-03-15T14:02:11, local wall clock
      tz_offset TEXT,                      -- +02:00 if known
      date_source TEXT,                    -- exif | video | filename | mtime
      lat REAL, lon REAL, place TEXT,
      width INTEGER, height INTEGER, duration REAL,
      camera TEXT,
      status TEXT NOT NULL DEFAULT 'new',  -- new | indexed | missing | error
      error TEXT,
      attempts INTEGER NOT NULL DEFAULT 0,
      thumb_key TEXT,                      -- relative path stem inside cache/thumbs
      phash INTEGER,                       -- 64-bit perceptual hash
      dup_of INTEGER REFERENCES media(id) ON DELETE SET NULL,
      is_screenshot INTEGER NOT NULL DEFAULT 0,
      sharpness REAL,                      -- variance of the Laplacian on the 1024 px thumb
      brightness REAL,                     -- mean luma 0..1
      indexed_at INTEGER,
      missing_since INTEGER,
      UNIQUE (user_id, repo_id, path)
    )
    """,
    "CREATE INDEX media_user_time ON media (user_id, taken_local, id)",
    "CREATE INDEX media_status ON media (status, mtime)",
    "CREATE INDEX media_user_hash ON media (user_id, content_hash)",
    "CREATE INDEX media_user_place ON media (user_id, place)",
    # AI job queue (Phase 3).
    """
    CREATE TABLE jobs (
      id INTEGER PRIMARY KEY,
      media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
      stage TEXT NOT NULL,                 -- embed | faces | ocr
      model_version TEXT NOT NULL,
      priority INTEGER NOT NULL DEFAULT 0, -- 0 = new photo, 1 = backfill
      status TEXT NOT NULL DEFAULT 'pending', -- pending | running | done | error
      attempts INTEGER NOT NULL DEFAULT 0,
      error TEXT,
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      UNIQUE (media_id, stage, model_version)
    )
    """,
    "CREATE INDEX jobs_pick ON jobs (status, priority, id)",
    """
    CREATE TABLE embeddings (
      media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      model_version TEXT NOT NULL,
      vec BLOB NOT NULL,                   -- float16, L2-normalised
      aesthetic REAL                       -- similarity to "a beautiful photo"
    )
    """,
    "CREATE INDEX embeddings_user ON embeddings (user_id, model_version)",
    """
    CREATE TABLE tags (
      media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
      label TEXT NOT NULL,
      score REAL NOT NULL,
      PRIMARY KEY (media_id, label)
    )
    """,
    "CREATE INDEX tags_label ON tags (label)",
    # People: names and manual fixes are not rebuildable -> back up daily.
    """
    CREATE TABLE people (
      id INTEGER PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      name TEXT,
      cover_face_id INTEGER,
      hidden INTEGER NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX people_user ON people (user_id)",
    """
    CREATE TABLE faces (
      id INTEGER PRIMARY KEY,
      media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL, -- 0..1 of the thumbnail
      det_score REAL,
      embedding BLOB NOT NULL,             -- float32, L2-normalised
      model_version TEXT NOT NULL,
      person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
      assign_source TEXT NOT NULL DEFAULT 'auto', -- auto | manual
      removed INTEGER NOT NULL DEFAULT 0   -- user said "not this person"; never auto-assign again
    )
    """,
    "CREATE INDEX faces_user_person ON faces (user_id, person_id)",
    "CREATE INDEX faces_media ON faces (media_id)",
    # Stories (Phase 4).
    """
    CREATE TABLE stories (
      id TEXT PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      for_date TEXT NOT NULL,              -- the day the story is shown, YYYY-MM-DD
      type TEXT NOT NULL,
      title TEXT NOT NULL,
      subtitle TEXT,
      items TEXT NOT NULL,                 -- JSON list of {media_id, duration, caption}
      cover INTEGER,
      score REAL NOT NULL DEFAULT 0,
      hidden INTEGER NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX stories_user_date ON stories (user_id, for_date)",
    """
    CREATE TABLE story_hidden_media (
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
      PRIMARY KEY (user_id, media_id)
    )
    """,
    """
    CREATE TABLE story_renders (
      story_id TEXT PRIMARY KEY REFERENCES stories(id) ON DELETE CASCADE,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      status TEXT NOT NULL DEFAULT 'pending', -- pending | running | done | error
      path TEXT,
      error TEXT,
      requested_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL
    )
    """,
    # On-demand crawl requests from the app, and worker state.
    """
    CREATE TABLE crawl_requests (
      user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
      requested_at INTEGER NOT NULL
    )
    """,
    "CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)",
]


def upgrade() -> None:
    for sql in STATEMENTS:
        op.execute(sql)


def downgrade() -> None:
    for table in [
        "kv", "crawl_requests", "story_renders", "story_hidden_media", "stories", "faces",
        "people", "tags", "embeddings", "jobs", "media", "repos", "users",
    ]:
        op.execute(f"DROP TABLE IF EXISTS {table}")
