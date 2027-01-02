"""補助的な情報源の点数が混ざった Advisory を再集計待ちに積む

Revision ID: 0011
Revises: 0010
Create Date: 2027-01-02

  深刻度の集計で CLEANSTART を「他に評価が無いときだけ使う」ようにした (src/intel/rollup.py)。
  既に集計した Advisory にも効くよう、CLEANSTART の点数を持つものを積み直す
"""
from __future__ import annotations

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT OR IGNORE INTO advisories_dirty (advisory_id) "
        "SELECT DISTINCT advisory_id FROM osv_records "
        "WHERE db_prefix = 'CLEANSTART' AND (cvss_score IS NOT NULL OR severity_label IS NOT NULL)"
    )


def downgrade() -> None:
    # 積んだ再集計待ちは次回の取り込みで消化されるだけなので戻すものはない
    pass
