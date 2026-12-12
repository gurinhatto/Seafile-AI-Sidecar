"""The curator: a language model's job queue, photo captions, story titles, people prompts.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-12
"""
from alembic import op
from sqlalchemy import text

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All IF NOT EXISTS / checked: SQLite DDL is not transactional, so a half-applied run must be able to retry.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_jobs (
          id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          kind TEXT NOT NULL,                  -- caption | story | person
          target TEXT NOT NULL,                -- media id | story id:basis | person id:size bucket
          model_version TEXT NOT NULL,
          priority INTEGER NOT NULL DEFAULT 3, -- 0 photos in coming stories, 1 stories, 2 people, 3 other photos
          rank REAL NOT NULL DEFAULT 0,        -- inside a priority, lower first (nicer photos first)
          status TEXT NOT NULL DEFAULT 'pending', -- pending | running | done | error
          attempts INTEGER NOT NULL DEFAULT 0,
          error TEXT,
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL,
          UNIQUE (kind, target, model_version)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS llm_jobs_pick ON llm_jobs (status, priority, rank, id)")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS media_caption (
          media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
          model_version TEXT NOT NULL,
          caption TEXT NOT NULL,
          tags TEXT NOT NULL DEFAULT '[]',     -- JSON: labels the model saw
          rejected TEXT NOT NULL DEFAULT '[]', -- JSON: classifier labels the model said are wrong
          updated_at INTEGER NOT NULL
        )
        """
    )
    # No foreign key to stories: build_stories deletes and re-inserts a day's stories, and the
    # titles must survive that. Rows are matched by story id plus a hash of what the story holds.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS story_ai (
          story_id TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          basis TEXT NOT NULL,
          model_version TEXT NOT NULL,
          title TEXT NOT NULL,
          subtitle TEXT,
          captions TEXT NOT NULL DEFAULT '{}', -- JSON: media id -> one-line caption
          updated_at INTEGER NOT NULL
        )
        """
    )
    cols = {r[1] for r in op.get_bind().execute(text("PRAGMA table_info(people)"))}
    if "album_title" not in cols:
        op.execute("ALTER TABLE people ADD COLUMN album_title TEXT")         # suggested by the model, never a name
    if "album_title_version" not in cols:
        op.execute("ALTER TABLE people ADD COLUMN album_title_version TEXT")
    if "naming_skipped" not in cols:
        op.execute("ALTER TABLE people ADD COLUMN naming_skipped INTEGER NOT NULL DEFAULT 0")


def downgrade() -> None:
    with op.batch_alter_table("people") as b:
        b.drop_column("naming_skipped")
        b.drop_column("album_title_version")
        b.drop_column("album_title")
    op.execute("DROP TABLE IF EXISTS story_ai")
    op.execute("DROP TABLE IF EXISTS media_caption")
    op.execute("DROP TABLE IF EXISTS llm_jobs")
