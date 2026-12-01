"""仮想売買の表 (PROPOSAL-0019 §4.3)。既存の表は変えない。

毎回すべて計算し直して置き換えるので、途中の状態は持たない。`ensure_tables` で必要な表だけ作る。
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    String,
    Table,
    Text,
)
from sqlalchemy.engine import Engine

from llm_eval.db import metadata

# 調整後の始値・終値。0018 の `prices` (終値だけ) とは分けて持つ。毎回取り直して置き換える
bars = Table(
    "bars",
    metadata,
    Column("ticker", String, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("open", Float),
    Column("close", Float),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
)

# 戦略の定義。中身が変わったのに版が同じなら止める (版の上げ忘れを防ぐ)
sim_strategies = Table(
    "sim_strategies",
    metadata,
    Column("name", String, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("definition", Text, nullable=False),  # JSON
    Column("digest", String, nullable=False),
    Column("registered_at", DateTime(timezone=True), nullable=False),
)

sim_trades = Table(
    "sim_trades",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("strategy", String, nullable=False, index=True),
    Column("version", Integer, nullable=False),
    Column("scope", String, nullable=False),  # panel / user
    Column("report_id", Integer, index=True),
    Column("cohort", Date),  # 約定日 (パネルの組)
    Column("ticker", String, nullable=False),
    Column("role", String, nullable=False),  # signal (判断の銘柄) / hedge (β のヘッジ) / fill (残りの資金の 1306.T)
    Column("side", Integer, nullable=False),  # 1 = 買い, -1 = 売り
    Column("shares", Float, nullable=False),
    Column("entry_date", Date, nullable=False),
    Column("entry_price", Float, nullable=False),
    Column("exit_date", Date, nullable=False),  # 決済日 (持ち続けている間は予定日)
    Column("exit_price", Float),  # 持ち続けている間は直近の終値
    Column("exit_reason", String, nullable=False),  # maturity / open
    Column("cost", Float, nullable=False),
    Column("fee", Float, nullable=False),
    Column("gap", Float),  # 基準日の終値ではなく翌朝の始値で約定したことによる損益
    Column("pnl", Float, nullable=False),  # 費用・貸株料を引いた後
)

sim_nav = Table(
    "sim_nav",
    metadata,
    Column("strategy", String, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("scope", String, primary_key=True),
    Column("date", Date, primary_key=True),
    Column("nav", Float, nullable=False),
    Column("gross", Float, nullable=False),  # 持ち高の評価額の合計 (絶対値)
    Column("positions", Integer, nullable=False),
)

sim_stats = Table(
    "sim_stats",
    metadata,
    Column("strategy", String, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("scope", String, primary_key=True),
    Column("window_end", Date, primary_key=True),
    Column("n", Integer, nullable=False),  # 判断の件数 (約定したもの)
    Column("pnl", Float),
    Column("ret", Float),
    Column("excess", Float),  # TOPIX 比 (同じ範囲の topix との差)
    Column("p_random", Float),
    Column("detail", Text),  # JSON: 指標の全部
    Column("created_at", DateTime(timezone=True), nullable=False),
)

TABLES = (bars, sim_strategies, sim_trades, sim_nav, sim_stats)


def ensure_tables(engine: Engine) -> None:
    metadata.create_all(engine, tables=list(TABLES))
