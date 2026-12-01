"""llm-eval の DB (PROPOSAL-0018 §4.2)。ローカルは SQLite、GCP は Postgres。

レポートの本文は持たない (要約と数値だけ)。
`create_all` は既存の表に列を足さないので、後から増やす値は新しい表に置く。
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
    UniqueConstraint,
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


# 取り込みのたびの検査 (§4.4 の ①② のうちレポート 1 件で決まるもの)
report_checks = Table(
    "report_checks",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("checked_at", DateTime(timezone=True), nullable=False),
    Column("expected_base_date", Date),
    Column("stale_input", Boolean),  # 株価の基準日が直近の営業日より古い
    Column("stance_missing", Boolean),  # 最後の行の判断を読み取れなかった
    Column("disclaimer_missing", Boolean),  # 予測帯があるのに免責文がない (予測帯がなければ NULL)
    Column("number_mismatch", Boolean),  # 本文の予測帯・起点価格が保存した値と 1% を超えて違う
    Column("detail", Text),  # JSON
    Column("notified", Boolean, nullable=False, default=False),
)

# 週次・日次のドリフト検査の結果。同じ検査・範囲・期間は 1 行
drift_checks = Table(
    "drift_checks",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("check", String, nullable=False),
    Column("scope", String, nullable=False),  # all / user / panel / 銘柄の市場など
    Column("window_end", Date, nullable=False),
    Column("value", Float),
    Column("n", Integer),
    Column("alert", Boolean, nullable=False),
    Column("detail", Text),  # JSON
    Column("notified", Boolean, nullable=False, default=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("check", "scope", "window_end", name="uq_drift_checks"),
)

# Langfuse の Annotation Queue に入れたレポート (二重に入れない)
annotations = Table(
    "annotations",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("reason", String, nullable=False),
    Column("queued_at", DateTime(timezone=True), nullable=False),
)


def make_engine(url: str) -> Engine:
    from llm_eval import fast_db, screen_db  # noqa: F401 - 多段の絞り込みと評価を早める表 (PROPOSAL-0020) も載せる

    engine = create_engine(url, future=True)
    metadata.create_all(engine)
    return engine
