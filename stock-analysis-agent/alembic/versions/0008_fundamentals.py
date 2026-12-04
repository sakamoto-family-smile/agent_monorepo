"""多段の絞り込み: EDINET の書類から取った決算の数字と、書類一覧を取り終えた日

Revision ID: 0008_fundamentals
Revises: 0007_report_short_verdict
Create Date: 2026-12-03

PROPOSAL-0020 PR3: 段 1 の決算の因子 (割安さ・質・業績の変化)。数字は提出日付きで持ち、
提出日の翌日から使う。テーブルを足すだけで、既存のテーブルは変えない。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_fundamentals"
down_revision: str | None = "0007_report_short_verdict"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOW = sa.text("CURRENT_TIMESTAMP")


def upgrade() -> None:
    op.create_table(
        "fundamentals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("doc_id", sa.String(), nullable=False, unique=True),
        sa.Column("ticker", sa.String(), nullable=False),
        sa.Column("doc_type", sa.String(), nullable=False),
        sa.Column("submit_date", sa.String(), nullable=False),
        sa.Column("period_end", sa.String(), nullable=True),
        sa.Column("period_kind", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("values", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(), server_default=_NOW),
    )
    op.create_index("idx_fundamentals_ticker_submit", "fundamentals", ["ticker", "submit_date"])
    op.create_table(
        "edinet_index_days",
        sa.Column("day", sa.String(), primary_key=True),
        sa.Column("n_docs", sa.Integer(), nullable=False),
        sa.Column("scanned_at", sa.String(), server_default=_NOW),
    )


def downgrade() -> None:
    op.drop_table("edinet_index_days")
    op.drop_index("idx_fundamentals_ticker_submit", table_name="fundamentals")
    op.drop_table("fundamentals")
