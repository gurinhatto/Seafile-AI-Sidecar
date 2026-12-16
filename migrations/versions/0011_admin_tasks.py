"""Maintenance tasks asked for on the admin page, carried out by the worker.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-16
"""
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_tasks (
          id INTEGER PRIMARY KEY,
          kind TEXT NOT NULL,                  -- crawl | stories | recluster | backup | music
          user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,  -- NULL: every user
          args TEXT NOT NULL DEFAULT '{}',     -- JSON, e.g. {"days": 3}
          status TEXT NOT NULL DEFAULT 'pending', -- pending | running | done | error
          result TEXT,
          requested_by INTEGER,                -- the admin's user id
          requested_at INTEGER NOT NULL,
          started_at INTEGER,
          finished_at INTEGER
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS admin_tasks_status ON admin_tasks (status, id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS admin_tasks")
