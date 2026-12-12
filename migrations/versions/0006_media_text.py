"""Text found in photos (OCR), searchable.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-12
"""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All IF NOT EXISTS: SQLite DDL is not transactional, so a half-applied run must be able to retry.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS media_text (
          media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
          model_version TEXT NOT NULL,
          text TEXT NOT NULL                 -- one line per text line, in reading order
        )
        """
    )
    op.execute("CREATE VIRTUAL TABLE IF NOT EXISTS media_fts USING fts5(body, tokenize = 'unicode61 remove_diacritics 2')")
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS media_text_cleanup AFTER DELETE ON media BEGIN
          DELETE FROM media_fts WHERE rowid = old.id;
          DELETE FROM media_text WHERE media_id = old.id;
        END
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS media_text_cleanup")
    op.execute("DROP TABLE IF EXISTS media_fts")
    op.execute("DROP TABLE IF EXISTS media_text")
