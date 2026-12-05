"""多段の絞り込み: 段 2 (軽い LLM) の元の回・モデルと、銘柄ごとの段 1 の順位・注意点

Revision ID: 0009_screen_stage2
Revises: 0008_fundamentals
Create Date: 2026-12-05

PROPOSAL-0020 PR4: 段 2 は段 1 の回 (``source_run_id``) の上位 100 と対照 20 を軽い LLM で点数付けする。
NULL を許す列を足すだけなので、既存の行 (段 1) はそのまま。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009_screen_stage2"
down_revision: str | None = "0008_fundamentals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("screen_runs") as batch:
        batch.add_column(sa.Column("source_run_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("model", sa.String(), nullable=True))
    with op.batch_alter_table("screen_scores") as batch:
        batch.add_column(sa.Column("prev_rank", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("risks", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("screen_scores") as batch:
        batch.drop_column("risks")
        batch.drop_column("prev_rank")
    with op.batch_alter_table("screen_runs") as batch:
        batch.drop_column("model")
        batch.drop_column("source_run_id")
