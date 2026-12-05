"""imports / import_rows (PROPOSAL-0021 PR4)

Revision ID: 0003
Revises: 0002
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "imports",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("applied_by", sa.Text),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
        sa.Column("summary", sa.JSON),
    )
    op.create_table(
        "import_rows",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "import_id", sa.Integer, sa.ForeignKey("imports.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("row_number", sa.Integer, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("data", sa.JSON),
        sa.Column("raw", sa.JSON),
        sa.Column("entry_id", sa.Integer),
        sa.Column("version", sa.Integer),
        sa.Column("matches", sa.JSON),
        sa.Column("default_action", sa.Text),
        sa.Column("decision", sa.Text),
        sa.Column("message", sa.Text),
    )
    op.create_index("ix_import_rows_import_id", "import_rows", ["import_id"])


def downgrade() -> None:
    op.drop_index("ix_import_rows_import_id", table_name="import_rows")
    op.drop_table("import_rows")
    op.drop_table("imports")
