"""add receipt fixes (original, read names, confirmation)

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9d0e1f2a3b4"
down_revision: str | Sequence[str] | None = "b8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("receipts", sa.Column("read_store", sa.String(length=120), nullable=False, server_default=""))
    op.add_column("receipts", sa.Column("original", sa.JSON(), nullable=True))
    op.add_column("receipts", sa.Column("fix_opened_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("receipts", sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("receipt_items", sa.Column("read_name", sa.String(length=120), nullable=False, server_default=""))
    op.execute("UPDATE receipts SET read_store = store")
    op.execute("UPDATE receipt_items SET read_name = name")


def downgrade() -> None:
    op.drop_column("receipt_items", "read_name")
    for name in ("confirmed_at", "fix_opened_at", "original", "read_store"):
        op.drop_column("receipts", name)
