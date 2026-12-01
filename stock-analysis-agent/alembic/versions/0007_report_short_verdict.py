"""reports に 5 営業日の判断と、過去の日付の分析の基準日を追加

Revision ID: 0007_report_short_verdict
Revises: 0006_screening
Create Date: 2026-12-02

PROPOSAL-0020 PR2 (§4.5): 5 営業日の判断 (A1) と、学習の締め切りより後の期間を当時の日付で
分析した基準日 (D、run_kind=backfill)。NULL を許すので既存の行はそのまま。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_report_short_verdict"
down_revision: str | None = "0006_screening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS: list[tuple[str, sa.types.TypeEngine]] = [
    ("stance_5d", sa.String()),
    ("confidence_5d", sa.String()),
    ("as_of", sa.String()),
]


def upgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        for name, type_ in _COLUMNS:
            batch.add_column(sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("reports") as batch:
        for name, _ in reversed(_COLUMNS):
            batch.drop_column(name)
