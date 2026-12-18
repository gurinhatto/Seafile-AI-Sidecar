"""OneDrive imports run from the admin console: the run, its batches and every file.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-18
"""
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS import_runs (
          id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,  -- the admin; files go to their library
          source TEXT NOT NULL,                -- folder in OneDrive, '' = all of it
          repo_id TEXT NOT NULL,
          repo_name TEXT NOT NULL,
          target TEXT NOT NULL DEFAULT '/',    -- folder inside the library
          batch_bytes INTEGER NOT NULL,
          only_media INTEGER NOT NULL DEFAULT 0,
          wait_index INTEGER NOT NULL DEFAULT 1,
          bwlimit_mb INTEGER NOT NULL DEFAULT 0,       -- download speed limit in MB/s, 0 = none
          allow_new_dates INTEGER NOT NULL DEFAULT 0,  -- go on when Seafile does not keep the dates
          want TEXT NOT NULL DEFAULT 'run',    -- what the admin asked: run | pause | cancel
          pause_after_batch INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'planning',  -- planning | running | paused | done | cancelled | error
          step TEXT,                           -- what it does now, in words
          progress TEXT,                       -- JSON: bytes, total, speed, eta of the current step
          error TEXT,
          files INTEGER NOT NULL DEFAULT 0,
          bytes INTEGER NOT NULL DEFAULT 0,
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL,
          finished_at INTEGER
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS import_batches (
          run_id INTEGER NOT NULL REFERENCES import_runs(id) ON DELETE CASCADE,
          n INTEGER NOT NULL,
          files INTEGER NOT NULL,
          bytes INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'planned',  -- planned | downloading | uploading | indexing | done | error
          uploaded INTEGER NOT NULL DEFAULT 0,
          started_at INTEGER,
          finished_at INTEGER,
          error TEXT,
          PRIMARY KEY (run_id, n)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS import_files (
          id INTEGER PRIMARY KEY,
          run_id INTEGER NOT NULL REFERENCES import_runs(id) ON DELETE CASCADE,
          batch INTEGER NOT NULL,
          path TEXT NOT NULL,                  -- relative to the run's OneDrive folder
          size INTEGER NOT NULL,
          mtime REAL NOT NULL,                 -- OneDrive's modified date
          hash TEXT,                           -- OneDrive's QuickXorHash
          status TEXT NOT NULL DEFAULT 'pending',  -- pending | uploaded | error
          error TEXT,
          UNIQUE (run_id, path)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS import_files_batch ON import_files (run_id, batch, status)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS import_files")
    op.execute("DROP TABLE IF EXISTS import_batches")
    op.execute("DROP TABLE IF EXISTS import_runs")
