"""llm-eval の DB (PROPOSAL-0018 §4.2)。ローカルは SQLite、GCP は Postgres。

レポートの本文は持たない (要約と数値だけ)。ドリフト検査の表 (drift_checks) は PR3 で足す。
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
)
from sqlalchemy.engine import Engine

metadata = MetaData()

report_snapshots = Table(
    "report_snapshots",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("ticker", String, nullable=False, index=True),
    Column("company_name", String),
    Column("created_at", String),
    Column("run_kind", String, nullable=False, index=True),
    Column("panel_version", String),
    Column("prompt_version", String),
    Column("code_version", String),
    Column("llm_model", String),
    Column("trace_id", String),
    Column("stance", String),
    Column("confidence", String),
    Column("base_date", Date),
    Column("base_close", Float),
    Column("horizon_days", Integer),
    Column("end_date", Date, index=True),
    Column("bands", Text),  # JSON {"10": 価格, ...}
    Column("report_length", Integer),
    Column("earnings_mentioned", Boolean),
    Column("input_status", Text),  # JSON
    Column("ingested_at", DateTime(timezone=True), nullable=False),
    # pending → scored / unscorable / failed
    Column("score_status", String, nullable=False, index=True),
    Column("score_attempts", Integer, nullable=False, default=0),
    Column("score_note", String),
)

outcomes = Table(
    "outcomes",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("scored_at", DateTime(timezone=True), nullable=False),
    Column("benchmark", String, nullable=False),
    Column("sector_etf", String),
    Column("end_close", Float, nullable=False),
    Column("ret_abs", Float, nullable=False),
    Column("ret_bench", Float, nullable=False),
    Column("ret_sector", Float),
    Column("beta", Float),
    Column("part_market", Float),
    Column("part_sector", Float),
    Column("part_idio", Float),
    Column("k", Float, nullable=False),
    Column("band_rel", Float),
    Column("band_abs", Float),
    Column("band_idio", Float),
    Column("actual_rel", String),
    Column("actual_abs", String),
    Column("actual_idio", String),
    Column("hit_rel", Boolean),
    Column("hit_abs", Boolean),
    Column("hit_idio", Boolean),
    Column("band_hit_80", Boolean),
    Column("band_hit_50", Boolean),
    Column("pit", Float),
    Column("brier_model", Float),
    Column("brier_base", Float),
    Column("crps_model", Float),
    Column("crps_base", Float),
    Column("langfuse_posted", Boolean, nullable=False, default=False),
)

disturbances = Table(
    "disturbances",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("market", Boolean),
    Column("sector", Boolean),
    Column("earnings", Boolean),  # 取得できなかったら NULL
    Column("macro", Boolean),
    Column("fx", Boolean),
    Column("corporate_action", Boolean),
    # 予測帯 (P10〜P90) を外れたときの主な要因: market / sector / earnings / corporate_action / unknown
    Column("primary_cause", String),
    Column("detail", Text),  # JSON
)

prices = Table(
    "prices",
    metadata,
    Column("ticker", String, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("close", Float, nullable=False),  # 調整後の終値 (取得した時点の値)
    Column("fetched_at", DateTime(timezone=True), nullable=False),
)

state = Table(
    "state",
    metadata,
    Column("key", String, primary_key=True),
    Column("value", String, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)


def make_engine(url: str) -> Engine:
    engine = create_engine(url, future=True)
    metadata.create_all(engine)
    return engine
