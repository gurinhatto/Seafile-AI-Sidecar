"""LAION aesthetic score per photo.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11
"""
from alembic import op
from sqlalchemy import text

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {r[1] for r in op.get_bind().execute(text("PRAGMA table_info(media)"))}
    if "aesthetic" not in cols:  # checked first: SQLite DDL is not transactional
        op.execute("ALTER TABLE media ADD COLUMN aesthetic REAL")  # about 1 to 10, higher is nicer


def downgrade() -> None:
    with op.batch_alter_table("media") as b:
        b.drop_column("aesthetic")
