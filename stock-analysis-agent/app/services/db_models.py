"""SQLAlchemy declarative models (PROPOSAL-0011 P2-B)。

旧 `database.py` の SQLite DDL を Python で表現し、dev=SQLite / prod=Postgres を
1 コードで扱う。Alembic autogenerate のターゲットも本 Base.metadata。

スコープ: core 4 テーブル (ticker_dictionary / price_cache / reports / alerts) +
edinet_documents (PROPOSAL-0011 P3-B で shared Cloud SQL へ移行)。
"""

from __future__ import annotations

from sqlalchemy import Float, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """全モデル共通のベース。Alembic の MetaData ターゲット。"""


# CURRENT_TIMESTAMP は SQLite / Postgres 双方で有効 (文字列 ISO 風)。
_NOW = text("CURRENT_TIMESTAMP")


class TickerDictionary(Base):
    __tablename__ = "ticker_dictionary"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_name: Mapped[str] = mapped_column(String, nullable=False)
    ticker: Mapped[str] = mapped_column(String, nullable=False)
    aliases: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'[]'"))
    market: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'unknown'")
    )
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)
    updated_at: Mapped[str] = mapped_column(String, server_default=_NOW)

    __table_args__ = (UniqueConstraint("company_name", "ticker", name="uq_ticker_dict"),)


class PriceCache(Base):
    __tablename__ = "price_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False)
    period: Mapped[str] = mapped_column(String, nullable=False)
    data: Mapped[str] = mapped_column(Text, nullable=False)
    cached_at: Mapped[str] = mapped_column(String, server_default=_NOW)
    expires_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (UniqueConstraint("ticker", "period", name="uq_price_cache"),)


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False, index=True)
    company_name: Mapped[str | None] = mapped_column(String, nullable=True)
    report_data: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)
    # ── 評価用 (PROPOSAL-0014)。0004 より前のレポートは空 ──
    # gateway に送った trace ID (= Langfuse の session ID)
    trace_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    llm_model: Mapped[str | None] = mapped_column(String, nullable=True)
    # 総合判断 bullish / neutral / bearish と確信度 high / medium / low
    stance: Mapped[str | None] = mapped_column(String, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String, nullable=True)
    # 予測帯: 基準日 (価格データの最終日) の終値と、horizon 営業日先の各パーセンタイル
    base_date: Mapped[str | None] = mapped_column(String, nullable=True)  # YYYY-MM-DD
    base_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    forecast_horizon_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    forecast_end_date: Mapped[str | None] = mapped_column(String, nullable=True)  # YYYY-MM-DD
    forecast_bands: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON {"10": 価格, ...}
    # ── 評価のメタ情報 (PROPOSAL-0018)。0005 より前のレポートは run_kind=user、他は空 ──
    run_kind: Mapped[str] = mapped_column(
        String, nullable=False, server_default=text("'user'"), index=True
    )  # user / panel / replay / backfill / funnel / funnel_control
    panel_version: Mapped[str | None] = mapped_column(String, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String, nullable=True)  # プロンプト一式のハッシュ
    code_version: Mapped[str | None] = mapped_column(String, nullable=True)  # イメージの git SHA
    input_status: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: 基準日・データ源の成否・ツール回数
    input_snapshot_uri: Mapped[str | None] = mapped_column(String, nullable=True)  # 再実行用の入力 (パネルだけ)
    # ── PROPOSAL-0020 §4.5。0007 より前のレポートは空 ──
    # 5 営業日の判断 (SHORT_VERDICT_ENABLED のときだけ書かせる)
    stance_5d: Mapped[str | None] = mapped_column(String, nullable=True)
    confidence_5d: Mapped[str | None] = mapped_column(String, nullable=True)
    # 過去の日付で分析したときの基準日 YYYY-MM-DD (run_kind=backfill)。前向きの分析は空
    as_of: Mapped[str | None] = mapped_column(String, nullable=True)


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False)
    alert_type: Mapped[str] = mapped_column(String, nullable=False)
    condition_data: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)


class WatchlistItem(Base):
    """ユーザー別マイリスト 1 銘柄 (PROPOSAL-0012)。"""

    __tablename__ = "watchlist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)

    __table_args__ = (
        UniqueConstraint("user_id", "ticker", name="uq_watchlist_user_ticker"),
    )


class EdinetDocument(Base):
    """EDINET 文書 INDEX (proposal 0006 Phase 1e / 0011 P3-B で Cloud SQL 化)。

    日付系 (submit_date / period_end / *_at) は ISO 文字列 (TEXT) で保持し、
    repo 側で date/datetime に変換する (旧 SQLite 実装との互換)。
    """

    __tablename__ = "edinet_documents"

    document_id: Mapped[str] = mapped_column(String, primary_key=True)
    edinet_code: Mapped[str] = mapped_column(String, nullable=False)
    securities_code: Mapped[str | None] = mapped_column(String, nullable=True)
    submitter_name: Mapped[str] = mapped_column(String, nullable=False)
    document_type: Mapped[str] = mapped_column(String, nullable=False)
    submit_date: Mapped[str] = mapped_column(String, nullable=False)  # YYYY-MM-DD
    period_end: Mapped[str | None] = mapped_column(String, nullable=True)
    description: Mapped[str] = mapped_column(Text, server_default=text("''"))
    withdrawal_status: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    disclosure_status: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    doc_info_edit_status: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    xbrl_flag: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    pdf_flag: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    attach_doc_flag: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    cache_uri: Mapped[str | None] = mapped_column(String, nullable=True)
    cached_at: Mapped[str | None] = mapped_column(String, nullable=True)
    first_seen_at: Mapped[str] = mapped_column(String, nullable=False, server_default=_NOW)
    last_index_refreshed_at: Mapped[str] = mapped_column(
        String, nullable=False, server_default=_NOW
    )

    __table_args__ = (
        Index("idx_edinet_docs_sec_code_date", "securities_code", "submit_date"),
        Index("idx_edinet_docs_edinet_code_date", "edinet_code", "submit_date"),
        Index("idx_edinet_docs_type_date", "document_type", "submit_date"),
    )


# ── 多段の絞り込み (PROPOSAL-0020) ──────────────────────────────────────────


class UniverseMember(Base):
    """月ごとのユニバース (JPX の上場銘柄一覧から、平均売買代金の上位)。``version`` は ``YYYY-MM``。"""

    __tablename__ = "universe_members"

    version: Mapped[str] = mapped_column(String, primary_key=True)
    ticker: Mapped[str] = mapped_column(String, primary_key=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    market: Mapped[str] = mapped_column(String, nullable=False)  # prime / standard / growth
    sector33: Mapped[str | None] = mapped_column(String, nullable=True)
    sector17: Mapped[str | None] = mapped_column(String, nullable=True)
    avg_trading_value: Mapped[float | None] = mapped_column(Float, nullable=True)  # 20 営業日の平均 (円)
    value_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    listed_as_of: Mapped[str | None] = mapped_column(String, nullable=True)  # JPX の一覧の日付 YYYY-MM-DD
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)


class ScreenRun(Base):
    """絞り込みの 1 回分 (段・版・基準日)。"""

    __tablename__ = "screen_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    stage: Mapped[int] = mapped_column(Integer, nullable=False)  # 1 / 2 / 3
    version: Mapped[str] = mapped_column(String, nullable=False)  # 因子・重みの版 (例 s1-v1)
    base_date: Mapped[str] = mapped_column(String, nullable=False)  # 価格の最終日 YYYY-MM-DD
    universe_version: Mapped[str] = mapped_column(String, nullable=False)
    n_universe: Mapped[int] = mapped_column(Integer, nullable=False)
    n_scored: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)
    # 段 2: 候補を選んだ段 1 の回と、点数を付けたモデル (gateway の別名)。段 1 は NULL (0009)
    source_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("stage", "version", "base_date", name="uq_screen_runs_stage_version_date"),
    )


class ScreenScore(Base):
    """1 回の絞り込みの銘柄ごとの点数。"""

    __tablename__ = "screen_scores"

    run_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String, primary_key=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1 が最上位。点数なしは NULL
    selected: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    control: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))  # 段 2 以降の対照
    sector33: Mapped[str | None] = mapped_column(String, nullable=True)
    factors: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: 因子の値
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)  # 段 2 の理由 (段 1 は NULL)
    # 段 2: 元の段 1 の順位と、モデルが挙げた注意点 (JSON の配列)。段 1 は NULL (0009)
    prev_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    risks: Mapped[str | None] = mapped_column(Text, nullable=True)


class Fundamental(Base):
    """EDINET の書類 (有報・半期・第 2 四半期) から取った決算の数字 (PROPOSAL-0020 PR3)。

    段 1 の決算の因子は、``submit_date`` の翌日から使う。読めなかった書類も ``status`` を付けて残し、
    次の回に取り直さない。``id`` は llm-eval が続きから読むための通し番号。
    """

    __tablename__ = "fundamentals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    ticker: Mapped[str] = mapped_column(String, nullable=False)
    doc_type: Mapped[str] = mapped_column(String, nullable=False)  # 120 / 140 / 160
    submit_date: Mapped[str] = mapped_column(String, nullable=False)  # YYYY-MM-DD
    period_end: Mapped[str | None] = mapped_column(String, nullable=True)
    period_kind: Mapped[str | None] = mapped_column(String, nullable=True)  # FY / HY / Q2 ...
    status: Mapped[str] = mapped_column(String, nullable=False)  # ok / empty / error
    values: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON: 決算の数字 (円・株)
    created_at: Mapped[str] = mapped_column(String, server_default=_NOW)

    __table_args__ = (Index("idx_fundamentals_ticker_submit", "ticker", "submit_date"),)


class EdinetIndexDay(Base):
    """書類一覧を取り終えた日 (決算の数字の取り直しで、さかのぼる位置を覚える)。"""

    __tablename__ = "edinet_index_days"

    day: Mapped[str] = mapped_column(String, primary_key=True)  # YYYY-MM-DD
    n_docs: Mapped[int] = mapped_column(Integer, nullable=False)
    scanned_at: Mapped[str] = mapped_column(String, server_default=_NOW)


__all__ = [
    "Base",
    "TickerDictionary",
    "PriceCache",
    "Report",
    "Alert",
    "EdinetDocument",
    "WatchlistItem",
    "UniverseMember",
    "ScreenRun",
    "ScreenScore",
    "Fundamental",
    "EdinetIndexDay",
]
