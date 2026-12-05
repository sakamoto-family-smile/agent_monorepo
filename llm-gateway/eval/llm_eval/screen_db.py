"""多段の絞り込み (PROPOSAL-0020) の採点の表。`db.metadata` に足し、`make_engine` で一緒に作る。"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
)

from llm_eval.db import metadata

# 取り込んだ絞り込みの回。採点するのは週の最後の営業日の回だけ (21 営業日先が重なりすぎないように)
screen_runs = Table(
    "screen_runs",
    metadata,
    Column("run_id", Integer, primary_key=True, autoincrement=False),
    Column("stage", Integer, nullable=False),
    Column("version", String, nullable=False),
    Column("base_date", Date, nullable=False, index=True),
    Column("end_date", Date, nullable=False),
    Column("universe_version", String),
    Column("week_end", Boolean, nullable=False),
    Column("status", String, nullable=False, index=True),  # pending / scored / skipped / error
    Column("note", String),
    Column("ingested_at", DateTime(timezone=True), nullable=False),
)

# 回の作られた時刻と元の回 (段 2・3)。仮想売買 (0019 の funnel_*) の約定日を決めるのに使う (PR5)。
# PR5 より前に取り込んだ回は行がない (基準日の 20:00 に作られたとみなす)
screen_run_info = Table(
    "screen_run_info",
    metadata,
    Column("run_id", Integer, primary_key=True, autoincrement=False),
    Column("created_at", String),  # エージェントの created_at (UTC の "YYYY-MM-DD HH:MM:SS")
    Column("source_run_id", Integer),
    Column("model", String),
)

screen_snapshots = Table(
    "screen_snapshots",
    metadata,
    Column("run_id", Integer, primary_key=True, autoincrement=False),
    Column("ticker", String, primary_key=True),
    Column("score", Float),
    Column("rank", Integer),
    Column("selected", Boolean),
    Column("control", Boolean),
    Column("sector33", String),
    Column("factors", Text),  # JSON
)

screen_outcomes = Table(
    "screen_outcomes",
    metadata,
    Column("run_id", Integer, primary_key=True, autoincrement=False),
    Column("ticker", String, primary_key=True),
    Column("ret", Float, nullable=False),  # 基準日の終値から 21 営業日後の終値までのリターン
    Column("ret_bench", Float, nullable=False),  # 同じ期間の TOPIX (1306.T)
    Column("excess", Float, nullable=False),
)

# 回ごとの指標。IC は点数と超過リターンの順位相関
screen_stats = Table(
    "screen_stats",
    metadata,
    Column("run_id", Integer, primary_key=True, autoincrement=False),
    Column("stage", Integer, nullable=False),
    Column("version", String, nullable=False),
    Column("base_date", Date, nullable=False),
    Column("end_date", Date, nullable=False),
    Column("n", Integer, nullable=False),
    Column("ic", Float),
    Column("top_decile_excess", Float),  # 上位 10% の平均超過リターン − 全体の平均
    Column("bottom_decile_excess", Float),
    Column("top_bottom", Float),  # 上位 10% − 下位 10%
    Column("selected_excess", Float),  # 選ばれた銘柄 (上位 100) の平均 − 全体の平均
    Column("universe_excess", Float),  # 全体の平均超過リターン (TOPIX 比)
    Column("detail", Text),  # JSON: 因子ごとの IC など
    Column("created_at", DateTime(timezone=True), nullable=False),
)

# 過去の検証に使う日足 (調整後の終値・出来高)。1 銘柄 1 行に圧縮して持ち、取り直さない
screen_bars = Table(
    "screen_bars",
    metadata,
    Column("ticker", String, primary_key=True),
    Column("first_date", Date),
    Column("last_date", Date),
    Column("n", Integer, nullable=False),
    Column("payload", LargeBinary),  # npz: d (1970-01-01 からの日数) / c (終値) / v (出来高)
    Column("requested_start", Date, nullable=False),
    Column("requested_end", Date, nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
)

# 決算の数字 (PROPOSAL-0020 PR3)。エージェントの `fundamentals` の写し (GET /internal/fundamentals)。
# 段 1 の版 2 の過去の検証に使う。数字は提出日の翌日から使う
fundamentals = Table(
    "fundamentals",
    metadata,
    Column("doc_id", String, primary_key=True),
    Column("agent_id", Integer, nullable=False, index=True),
    Column("ticker", String, nullable=False, index=True),
    Column("doc_type", String, nullable=False),
    Column("submit_date", Date, nullable=False),
    Column("period_end", Date),
    Column("period_kind", String),
    Column("status", String, nullable=False),
    Column("values", Text),  # JSON
)

# 時価総額の計算に使う日足 (分割だけを調整した終値と、分割の倍率)。1 銘柄 1 行に圧縮して持つ
screen_split_bars = Table(
    "screen_split_bars",
    metadata,
    Column("ticker", String, primary_key=True),
    Column("payload", LargeBinary),  # npz: d (1970-01-01 からの日数) / c (分割調整の終値) / s (分割の倍率。なければ 0)
    Column("requested_start", Date, nullable=False),
    Column("requested_end", Date, nullable=False),
    Column("fetched_at", DateTime(timezone=True), nullable=False),
)
