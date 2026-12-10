"""Files index (Files area of the app) and daily suggestion cache.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10

SQLite runs these statements one by one (no transactional DDL), so a run that
stopped halfway leaves some of them applied. Every step checks first, so the
migration can simply run again.
"""
from alembic import op
from sqlalchemy import text

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {r[1] for r in op.get_bind().execute(text(f"PRAGMA table_info({table})"))}


def upgrade() -> None:
    cols = _columns("repos")
    # Who owns the library: repo (mine) | srepo (shared with me) | grepo (group).
    if "kind" not in cols:
        op.execute("ALTER TABLE repos ADD COLUMN kind TEXT")
    if "owner" not in cols:
        op.execute("ALTER TABLE repos ADD COLUMN owner TEXT")
    # Every file the user can read, except in encrypted libraries.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
          id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          repo_id TEXT NOT NULL,
          path TEXT NOT NULL,
          name TEXT NOT NULL,
          ext TEXT,
          type_group TEXT NOT NULL,            -- video | document | other
          sub_type TEXT NOT NULL,              -- video | pdf | word | excel | powerpoint | text | image | audio | archive | other
          size INTEGER,
          mtime INTEGER,
          UNIQUE (user_id, repo_id, path)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS files_user_mtime ON files (user_id, mtime, id)")
    op.execute("CREATE INDEX IF NOT EXISTS files_user_type ON files (user_id, type_group, sub_type, mtime, id)")
    op.execute("CREATE INDEX IF NOT EXISTS files_user_size ON files (user_id, size)")
    # AI picks, refreshed once a day per user and view. Stores ids, not full objects.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS suggestion_cache (
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          view TEXT NOT NULL,
          day TEXT NOT NULL,
          payload TEXT NOT NULL,
          PRIMARY KEY (user_id, view)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS suggestion_cache")
    op.execute("DROP TABLE IF EXISTS files")
    with op.batch_alter_table("repos") as b:
        b.drop_column("owner")
        b.drop_column("kind")
