"""詳細レポートの評価を早める (PROPOSAL-0020 §4.5) ための表。`db.metadata` に足し、`make_engine` で一緒に作る。

`report_snapshots` には列を足せない (`create_all` は既存の表を変えない) ので、レポートごとの追加の値は
`report_extras` に置く。
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    String,
    Table,
    Text,
)

from llm_eval.db import metadata

# 取り込んだレポートの追加の値: 5 営業日の判断 (A1) と、過去の日付の分析の基準日 (D)
report_extras = Table(
    "report_extras",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("as_of", Date),
    Column("stance_5d", String),
    Column("confidence_5d", String),
    Column("end_date_5d", Date, index=True),
    # 5 営業日の判断の採点: pending → scored / unscorable。判断がなければ none
    Column("short_status", String, nullable=False, index=True),
)

# A1. 5 営業日の判断の採点 (既存の `outcomes` は変えない)
outcomes_short = Table(
    "outcomes_short",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("scored_at", DateTime(timezone=True), nullable=False),
    Column("benchmark", String, nullable=False),
    Column("ret_abs", Float, nullable=False),
    Column("ret_bench", Float, nullable=False),
    Column("excess", Float, nullable=False),
    Column("k", Float, nullable=False),
    Column("band_rel", Float, nullable=False),
    Column("actual_rel", String, nullable=False),
    Column("hit_rel", Boolean),
    Column("brier_model", Float),
    Column("brier_base", Float),
)

# B1. 相場・業種・段 1 の因子で説明できる動きを除いた、個別部分のリターン (21 営業日) とその採点
outcomes_resid = Table(
    "outcomes_resid",
    metadata,
    Column("report_id", Integer, primary_key=True, autoincrement=False),
    Column("scored_at", DateTime(timezone=True), nullable=False),
    # 計算できなかった (米国株・履歴が足りない など) ときは値が空で note に理由
    Column("excess", Float),  # TOPIX 比の超過リターン
    Column("fitted", Float),  # 業種と因子で説明できる分
    Column("resid", Float),  # 残り (個別部分)
    Column("r2", Float),  # その基準日の横断面の回帰の決定係数
    Column("n_universe", Integer),
    Column("band", Float),  # 中立の幅 (outcomes の band_idio)
    Column("actual_resid", String),
    Column("hit_resid", Boolean),
    Column("note", String),
)

# D. 学習の締め切りより後の期間の、過去の日付の分析の計画と進み具合
backfill_jobs = Table(
    "backfill_jobs",
    metadata,
    Column("as_of", Date, primary_key=True),
    Column("ticker", String, primary_key=True),
    Column("name", String),
    Column("control", Boolean, nullable=False),  # 対照 (段 1 の上位以外からランダム)
    Column("rank", Integer),
    Column("score", Float),
    Column("sector33", String),
    Column("status", String, nullable=False, index=True),  # pending / done / failed
    Column("report_id", Integer),
    Column("attempts", Integer, nullable=False, default=0),
    Column("note", String),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# D. 月ごとの締め切りの確認。モデルがその月の騰落率を言い当てたら、その月は使わない
backfill_probes = Table(
    "backfill_probes",
    metadata,
    Column("month", String, primary_key=True),  # YYYY-MM
    Column("known", Boolean, nullable=False),
    Column("hits", Integer, nullable=False),  # 実際の騰落率に近い答えの数
    Column("answered", Integer, nullable=False),  # null でない答えの数
    Column("event", Text),  # モデルが挙げた出来事 (人が確かめる)
    Column("detail", Text),  # JSON: 銘柄ごとの答えと実際
    Column("probed_at", DateTime(timezone=True), nullable=False),
)
