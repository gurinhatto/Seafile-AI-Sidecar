"""Text inside documents, for /files/search.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-12
"""
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All IF NOT EXISTS: SQLite DDL is not transactional, so a half-applied run must be able to retry.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS file_text (
          file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
          size INTEGER, mtime INTEGER,      -- the version that was read; a change means read again
          status TEXT NOT NULL,             -- done | skipped | error
          attempts INTEGER NOT NULL DEFAULT 0,
          error TEXT,
          updated_at INTEGER NOT NULL
        )
        """
    )
    # rowid = files.id. Rebuildable from Seafile, so it needs no backup.
    op.execute("CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5(body, tokenize = 'unicode61 remove_diacritics 2')")
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS files_text_cleanup AFTER DELETE ON files BEGIN
          DELETE FROM file_fts WHERE rowid = old.id;
          DELETE FROM file_text WHERE file_id = old.id;
        END
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS files_text_cleanup")
    op.execute("DROP TABLE IF EXISTS file_fts")
    op.execute("DROP TABLE IF EXISTS file_text")
