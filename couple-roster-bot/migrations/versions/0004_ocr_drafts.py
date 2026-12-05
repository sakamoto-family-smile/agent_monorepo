"""ocr_drafts (PROPOSAL-0021 PR5)

Revision ID: 0004
Revises: 0003
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ocr_drafts",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("people", sa.JSON),
    )
    op.create_index("ix_ocr_drafts_status_created_at", "ocr_drafts", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_ocr_drafts_status_created_at", table_name="ocr_drafts")
    op.drop_table("ocr_drafts")
