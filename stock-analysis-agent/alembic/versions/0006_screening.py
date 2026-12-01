"""多段の絞り込み: ユニバース・絞り込みの回・銘柄ごとの点数

Revision ID: 0006_screening
Revises: 0005_report_eval_meta
Create Date: 2026-11-29

PROPOSAL-0020 PR1: 日本株 約 1000 銘柄の段 1 の点数を毎日保存し、llm-eval が採点する。
テーブルを足すだけで、既存のテーブルは変えない。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_screening"
down_revision: str | None = "0005_report_eval_meta"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOW = sa.text("CURRENT_TIMESTAMP")


def upgrade() -> None:
    op.create_table(
        "universe_members",
        sa.Column("version", sa.String(), primary_key=True),
        sa.Column("ticker", sa.String(), primary_key=True),
        sa.Column("code", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=True),
        sa.Column("market", sa.String(), nullable=False),
        sa.Column("sector33", sa.String(), nullable=True),
        sa.Column("sector17", sa.String(), nullable=True),
        sa.Column("avg_trading_value", sa.Float(), nullable=True),
        sa.Column("value_rank", sa.Integer(), nullable=False),
        sa.Column("listed_as_of", sa.String(), nullable=True),
        sa.Column("created_at", sa.String(), server_default=_NOW),
    )
    op.create_table(
        "screen_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("stage", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("base_date", sa.String(), nullable=False),
        sa.Column("universe_version", sa.String(), nullable=False),
        sa.Column("n_universe", sa.Integer(), nullable=False),
        sa.Column("n_scored", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(), server_default=_NOW),
        sa.UniqueConstraint("stage", "version", "base_date", name="uq_screen_runs_stage_version_date"),
    )
    op.create_table(
        "screen_scores",
        sa.Column("run_id", sa.Integer(), primary_key=True),
        sa.Column("ticker", sa.String(), primary_key=True),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("rank", sa.Integer(), nullable=True),
        sa.Column("selected", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("control", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("sector33", sa.String(), nullable=True),
        sa.Column("factors", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("screen_scores")
    op.drop_table("screen_runs")
    op.drop_table("universe_members")
