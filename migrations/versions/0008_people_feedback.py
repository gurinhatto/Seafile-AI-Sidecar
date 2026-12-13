"""People feedback: "not this person" per face, and "these are different people".

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13
"""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # All IF NOT EXISTS: SQLite DDL is not transactional, so a half-applied run must be able to retry.
    # A face the user said is not this person: never assigned to them again, and used as a
    # counter-example when new faces are matched to them.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS face_rejections (
          face_id INTEGER NOT NULL REFERENCES faces(id) ON DELETE CASCADE,
          person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          created_at INTEGER NOT NULL,
          PRIMARY KEY (face_id, person_id)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS face_rejections_person ON face_rejections (person_id)")
    # Two people the user said are not the same: never suggested for a merge again.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS people_distinct (
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          a INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,  -- a < b
          b INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
          created_at INTEGER NOT NULL,
          PRIMARY KEY (a, b)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS people_distinct")
    op.execute("DROP TABLE IF EXISTS face_rejections")
