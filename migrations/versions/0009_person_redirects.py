"""Where a deleted person went: an old person id keeps working for a while.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-15
"""
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A merge or a re-clustering deletes unnamed people; phones may still hold their ids.
    # No foreign keys on the ids: old_id is gone by design, and new_id may go later too
    # (its own redirect then continues the chain).
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS person_redirects (
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          old_id INTEGER NOT NULL,
          new_id INTEGER NOT NULL,
          created_at INTEGER NOT NULL,
          PRIMARY KEY (user_id, old_id)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS person_redirects")
