"""Per-user tag counts that GET /tags reads.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-12
"""
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # IF NOT EXISTS: SQLite DDL is not transactional, so a half-applied run must be able to retry.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS tag_counts (
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          label TEXT NOT NULL,              -- canonical id, e.g. beach
          count INTEGER NOT NULL,
          cover_media_id INTEGER,
          PRIMARY KEY (user_id, label)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS tag_counts")
