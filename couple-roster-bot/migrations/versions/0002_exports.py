"""exports (PROPOSAL-0021 PR3)

Revision ID: 0002
Revises: 0001
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "exports",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("requested_by", sa.Text, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("row_count", sa.Integer),
        sa.Column("message", sa.Text),
    )
    op.create_index("ix_entries_deleted_at", "entries", ["deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_entries_deleted_at", table_name="entries")
    op.drop_table("exports")
