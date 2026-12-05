"""entries / entry_history / processed_events (PROPOSAL-0021 PR1)

Revision ID: 0001
Revises:
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "entries",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("kana", sa.Text),
        sa.Column("postal_code", sa.Text),
        sa.Column("address1", sa.Text, nullable=False),
        sa.Column("address2", sa.Text),
        sa.Column("relation", sa.Text, nullable=False),
        sa.Column("side", sa.Text),
        sa.Column("note", sa.Text),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("updated_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
    )
    op.create_index("ix_entries_kana", "entries", ["kana"])
    op.create_index("ix_entries_relation", "entries", ["relation"])
    op.create_index("ix_entries_postal_code", "entries", ["postal_code"])
    op.create_table(
        "entry_history",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "entry_id", sa.Integer, sa.ForeignKey("entries.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("before", sa.JSON),
        sa.Column("after", sa.JSON),
        sa.Column("changed_by", sa.Text, nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_entry_history_entry_id", "entry_history", ["entry_id"])
    op.create_table(
        "processed_events",
        sa.Column("webhook_event_id", sa.Text, primary_key=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("processed_events")
    op.drop_index("ix_entry_history_entry_id", table_name="entry_history")
    op.drop_table("entry_history")
    op.drop_index("ix_entries_postal_code", table_name="entries")
    op.drop_index("ix_entries_relation", table_name="entries")
    op.drop_index("ix_entries_kana", table_name="entries")
    op.drop_table("entries")
