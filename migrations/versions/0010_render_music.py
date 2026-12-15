"""The song mixed into a story video.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-15
"""
from alembic import op
from sqlalchemy import text

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL: rendered before videos had music (or not rendered yet); "": rendered silent
    # because the music folder was empty; else the track id.
    cols = [r[1] for r in op.get_bind().execute(text("PRAGMA table_info(story_renders)"))]
    if "music" not in cols:  # SQLite DDL is not transactional: a half-applied run must retry
        op.execute("ALTER TABLE story_renders ADD COLUMN music TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE story_renders DROP COLUMN music")
