"""OneDrive import: folders OneDrive refuses to list, and the ones the admin chose to leave out.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-18
"""
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE import_runs ADD COLUMN unreadable TEXT NOT NULL DEFAULT '[]'")    # found at the last listing
    op.execute("ALTER TABLE import_runs ADD COLUMN skip_folders TEXT NOT NULL DEFAULT '[]'")  # left out by the admin


def downgrade() -> None:
    op.execute("ALTER TABLE import_runs DROP COLUMN skip_folders")
    op.execute("ALTER TABLE import_runs DROP COLUMN unreadable")
