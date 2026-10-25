"""task payload, output and timestamps (Phase 4 worker)

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("payload", sa.Text(), server_default="", nullable=False))
    op.add_column("tasks", sa.Column("output", sa.Text(), server_default="", nullable=False))
    op.add_column("tasks", sa.Column("created_at", sa.String(), server_default="", nullable=False))
    op.add_column("tasks", sa.Column("started_at", sa.String(), nullable=True))
    op.add_column("tasks", sa.Column("finished_at", sa.String(), nullable=True))


def downgrade() -> None:
    for col in ("finished_at", "started_at", "created_at", "output", "payload"):
        op.drop_column("tasks", col)
