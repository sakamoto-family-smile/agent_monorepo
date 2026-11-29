"""0005_report_eval_meta が models と一致し、既存のレポートを user として残し、戻せることの確認 (PROPOSAL-0018)。"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from services.db_models import Report

import config
from alembic import command

ROOT = Path(__file__).resolve().parents[1]
_NEW = {"run_kind", "panel_version", "prompt_version", "code_version", "input_status", "input_snapshot_uri"}


def _alembic(url: str, monkeypatch) -> Config:
    monkeypatch.setattr(config.settings, "database_url", url)
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    return cfg


def test_upgrade_keeps_old_reports_as_user_and_downgrade_restores(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    cfg = _alembic(f"sqlite+aiosqlite:///{db}", monkeypatch)

    command.upgrade(cfg, "0004_report_evaluation")
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO reports (ticker, report_data) VALUES ('7203.T', '{}')"))

        command.upgrade(cfg, "head")
        cols = {c["name"] for c in sa.inspect(engine).get_columns("reports")}
        assert cols == {c.name for c in Report.__table__.columns}
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT run_kind, prompt_version FROM reports")).one() == ("user", None)

        command.downgrade(cfg, "0004_report_evaluation")
        cols = {c["name"] for c in sa.inspect(sa.create_engine(f"sqlite:///{db}")).get_columns("reports")}
        assert cols.isdisjoint(_NEW) and "trace_id" in cols
    finally:
        engine.dispose()
