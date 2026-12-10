"""Files index (Files area of the app) and daily suggestion cache.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

STATEMENTS = [
    # Who owns the library: repo (mine) | srepo (shared with me) | grepo (group).
    "ALTER TABLE repos ADD COLUMN kind TEXT",
    "ALTER TABLE repos ADD COLUMN owner TEXT",
    # Every file the user can read, except in encrypted libraries.
    """
    CREATE TABLE files (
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
    """,
    "CREATE INDEX files_user_mtime ON files (user_id, mtime, id)",
    "CREATE INDEX files_user_type ON files (user_id, type_group, sub_type, mtime, id)",
    "CREATE INDEX files_user_size ON files (user_id, size)",
    # AI picks, refreshed once a day per user and view. Stores ids, not full objects.
    """
    CREATE TABLE suggestion_cache (
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      view TEXT NOT NULL,
      day TEXT NOT NULL,
      payload TEXT NOT NULL,
      PRIMARY KEY (user_id, view)
    )
    """,
]


def upgrade() -> None:
    for sql in STATEMENTS:
        op.execute(sql)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS suggestion_cache")
    op.execute("DROP TABLE IF EXISTS files")
    with op.batch_alter_table("repos") as b:
        b.drop_column("owner")
        b.drop_column("kind")
