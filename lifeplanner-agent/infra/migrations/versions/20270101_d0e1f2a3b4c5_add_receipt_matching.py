"""link receipts to transactions

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2027-01-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d0e1f2a3b4c5"
down_revision: str | Sequence[str] | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("receipts", sa.Column("transaction_source_id", sa.String(length=128), nullable=True))
    op.add_column("receipts", sa.Column("matched_by", sa.String(length=8), nullable=True))
    op.add_column("receipts", sa.Column("match_asked", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("receipts", sa.Column("match_rejected", sa.JSON(), nullable=False, server_default="[]"))
    op.create_index(
        "uq_receipts_transaction", "receipts", ["household_id", "transaction_source_id"], unique=True
    )


def downgrade() -> None:
    op.drop_index("uq_receipts_transaction", table_name="receipts")
    for name in ("match_rejected", "match_asked", "matched_by", "transaction_source_id"):
        op.drop_column("receipts", name)
