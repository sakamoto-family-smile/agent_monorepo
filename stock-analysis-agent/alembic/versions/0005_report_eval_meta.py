"""reports に評価のメタ情報 (分析の種類・版・入力の状態) を追加

Revision ID: 0005_report_eval_meta
Revises: 0004_report_evaluation
Create Date: 2026-11-29

PROPOSAL-0018: 利用者の分析と固定パネル・再実行を分けて集計し、モデルやプロンプトの変化と
入力のドリフトを見分けるため。既存のレポートは run_kind=user、他の列は空のまま。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_report_eval_meta"
down_revision: str | None = "0004_report_evaluation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS: list[tuple[str, sa.types.TypeEngine]] = [
    ("panel_version", sa.String()),
    ("prompt_version", sa.String()),
    ("code_version", sa.String()),
    ("input_status", sa.Text()),
    ("input_snapshot_uri", sa.String()),
]


def upgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        batch.add_column(
            sa.Column("run_kind", sa.String(), nullable=False, server_default=sa.text("'user'"))
        )
        for name, type_ in _COLUMNS:
            batch.add_column(sa.Column(name, type_, nullable=True))
    op.create_index("ix_reports_run_kind", "reports", ["run_kind"])


def downgrade() -> None:
    op.drop_index("ix_reports_run_kind", table_name="reports")
    with op.batch_alter_table("reports") as batch:
        for name, _ in reversed(_COLUMNS):
            batch.drop_column(name)
        batch.drop_column("run_kind")
