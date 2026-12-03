"""0007_report_short_verdict が models と一致し、既存のレポートを空のまま残し、戻せることの確認 (PROPOSAL-0020)。"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from services.db_models import Report

import config
from alembic import command

ROOT = Path(__file__).resolve().parents[1]
_NEW = {"stance_5d", "confidence_5d", "as_of"}


def _alembic(url: str, monkeypatch) -> Config:
    monkeypatch.setattr(config.settings, "database_url", url)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def test_upgrade_adds_nullable_columns_and_downgrade_restores(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    cfg = _alembic(f"sqlite+aiosqlite:///{db}", monkeypatch)

    command.upgrade(cfg, "0006_screening")
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO reports (ticker, report_data) VALUES ('7203.T', '{}')"))

        command.upgrade(cfg, "head")
        cols = {c["name"] for c in sa.inspect(engine).get_columns("reports")}
        assert _NEW <= cols
        assert cols == {c.name for c in Report.__table__.columns}
        with engine.connect() as conn:
            row = conn.execute(sa.text("SELECT run_kind, stance_5d, as_of FROM reports")).one()
            assert row == ("user", None, None)

        command.downgrade(cfg, "0006_screening")
        cols = {c["name"] for c in sa.inspect(sa.create_engine(f"sqlite:///{db}")).get_columns("reports")}
        assert cols.isdisjoint(_NEW) and "run_kind" in cols
    finally:
        engine.dispose()
