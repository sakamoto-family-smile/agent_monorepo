"""DB アクセス層 (PROPOSAL-0011 P2-B: SQLAlchemy async)。

旧 raw aiosqlite 実装を SQLAlchemy 2.0 async に置換し、dev=SQLite / prod=Postgres
(shared Cloud SQL) を 1 コードで扱う。公開関数のシグネチャと戻り値の形は従来と
互換を保つ (呼び出し側無改修):
  - init_db()
  - lookup_ticker(company_name) -> dict | None  (ticker/company_name/aliases/market...)
  - get_cached_price(ticker, period) -> list | None  (data 列を json.loads した中身)
  - set_cached_price(ticker, period, data) -> None
  - save_report(ticker, company_name, report_data) -> int  (report_id)
  - get_reports(ticker, limit) -> list[dict]  (report_data は JSON 文字列のまま)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select

import config
from services.db_engine import get_engine, get_sessionmaker
from services.db_models import (
    Base,
    PriceCache,
    Report,
    TickerDictionary,
    WatchlistItem,
)

logger = logging.getLogger(__name__)


async def init_db() -> None:
    """スキーマ作成 (db_auto_create 時のみ) + ticker 辞書 seed。

    prod Postgres は `db_auto_create=false` + alembic でスキーマ管理するため、
    ここでは seed のみ行う (alembic upgrade はコンテナ起動時に実施)。
    """
    if config.settings.db_auto_create:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    await _seed_ticker_dictionary()
    logger.info("Database initialized (url dialect=%s)", _dialect())


def _dialect() -> str:
    return config.settings.resolved_database_url.split(":", 1)[0]


_SEED_STOCKS: list[tuple[str, str, list[str], str]] = [
    ("トヨタ", "7203.T", ["toyota", "トヨタ自動車", "Toyota Motor"], "TSE"),
    ("ソニー", "6758.T", ["sony", "ソニーグループ", "Sony Group"], "TSE"),
    ("ソフトバンク", "9984.T", ["softbank", "ソフトバンクグループ"], "TSE"),
    ("任天堂", "7974.T", ["nintendo", "Nintendo"], "TSE"),
    ("ホンダ", "7267.T", ["honda", "本田技研工業", "Honda Motor"], "TSE"),
    ("三菱UFJ", "8306.T", ["mufg", "三菱UFJフィナンシャル"], "TSE"),
    ("キーエンス", "6861.T", ["keyence", "Keyence"], "TSE"),
    ("東京エレクトロン", "8035.T", ["tokyo electron", "tel", "東エレク"], "TSE"),
    ("ファーストリテイリング", "9983.T", ["fast retailing", "ユニクロ", "uniqlo"], "TSE"),
    ("信越化学", "4063.T", ["shin-etsu chemical", "shin-etsu"], "TSE"),
    ("リクルート", "6098.T", ["recruit", "リクルートホールディングス"], "TSE"),
    ("エムスリー", "2413.T", ["m3", "M3"], "TSE"),
    ("オリエンタルランド", "4661.T", ["oriental land", "ディズニーランド", "TDL"], "TSE"),
    ("日本電産", "6594.T", ["nidec", "ニデック"], "TSE"),
    ("村田製作所", "6981.T", ["murata", "murata manufacturing"], "TSE"),
    ("アップル", "AAPL", ["apple", "Apple Inc"], "NASDAQ"),
    ("マイクロソフト", "MSFT", ["microsoft", "Microsoft Corp"], "NASDAQ"),
    ("グーグル", "GOOGL", ["google", "alphabet", "Alphabet"], "NASDAQ"),
    ("アマゾン", "AMZN", ["amazon", "Amazon.com"], "NASDAQ"),
    ("エヌビディア", "NVDA", ["nvidia", "NVIDIA"], "NASDAQ"),
    ("メタ", "META", ["meta", "facebook", "Meta Platforms"], "NASDAQ"),
    ("テスラ", "TSLA", ["tesla", "Tesla Inc"], "NASDAQ"),
    ("ネットフリックス", "NFLX", ["netflix", "Netflix Inc"], "NASDAQ"),
]


async def _seed_ticker_dictionary() -> None:
    """共通銘柄を辞書に seed する (存在チェックで冪等)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        for company_name, ticker, aliases, market in _SEED_STOCKS:
            exists = await session.scalar(
                select(TickerDictionary.id).where(
                    TickerDictionary.company_name == company_name,
                    TickerDictionary.ticker == ticker,
                )
            )
            if exists is None:
                session.add(
                    TickerDictionary(
                        company_name=company_name,
                        ticker=ticker,
                        aliases=json.dumps(aliases, ensure_ascii=False),
                        market=market,
                    )
                )
        await session.commit()


def _ticker_row_to_dict(row: TickerDictionary) -> Dict[str, Any]:
    return {
        "id": row.id,
        "company_name": row.company_name,
        "ticker": row.ticker,
        "aliases": row.aliases,
        "market": row.market,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def lookup_ticker(company_name: str) -> Optional[Dict[str, Any]]:
    """会社名/エイリアスからティッカー辞書を引く (完全一致 → エイリアス一致)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        exact = await session.scalar(
            select(TickerDictionary).where(
                TickerDictionary.company_name == company_name
            ).limit(1)
        )
        if exact is not None:
            return _ticker_row_to_dict(exact)

        rows = (await session.scalars(select(TickerDictionary))).all()
        needle = company_name.lower()
        for row in rows:
            try:
                aliases = json.loads(row.aliases or "[]")
            except json.JSONDecodeError:
                aliases = []
            if needle in [str(a).lower() for a in aliases]:
                return _ticker_row_to_dict(row)
    return None


async def get_cached_price(ticker: str, period: str) -> Optional[List]:
    """有効期限内のキャッシュ価格データ (list) を返す。期限切れ/不在は None。"""
    sm = get_sessionmaker()
    async with sm() as session:
        row = await session.scalar(
            select(PriceCache).where(
                PriceCache.ticker == ticker, PriceCache.period == period
            ).limit(1)
        )
        if row is None:
            return None
        # expires_at は ISO 文字列。現在時刻 (naive ISO) と文字列比較せず datetime で比較。
        if not _is_future(row.expires_at):
            return None
        try:
            return json.loads(row.data)
        except json.JSONDecodeError:
            return None


def _is_future(iso_ts: str) -> bool:
    try:
        return datetime.fromisoformat(iso_ts) > datetime.now()
    except ValueError:
        return False


async def set_cached_price(ticker: str, period: str, data: Dict) -> None:
    """価格データをキャッシュ (UNIQUE(ticker, period) で upsert)。"""
    expires_at = (
        datetime.now() + timedelta(hours=config.settings.price_cache_ttl_hours)
    ).isoformat()
    payload = json.dumps(data)
    sm = get_sessionmaker()
    async with sm() as session:
        row = await session.scalar(
            select(PriceCache).where(
                PriceCache.ticker == ticker, PriceCache.period == period
            ).limit(1)
        )
        if row is None:
            session.add(
                PriceCache(
                    ticker=ticker, period=period, data=payload, expires_at=expires_at
                )
            )
        else:
            row.data = payload
            row.expires_at = expires_at
            row.cached_at = datetime.now().isoformat()
        await session.commit()


@dataclass(frozen=True)
class ReportEvaluation:
    """後から採点するために残す、分析時点の判断と予測 (PROPOSAL-0014)。"""

    trace_id: Optional[str] = None
    llm_model: Optional[str] = None
    stance: Optional[str] = None
    confidence: Optional[str] = None
    base_date: Optional[str] = None
    base_close: Optional[float] = None
    forecast_horizon_days: Optional[int] = None
    forecast_end_date: Optional[str] = None
    forecast_bands: Optional[Dict[int, float]] = None
    # PROPOSAL-0018
    run_kind: str = "user"
    panel_version: Optional[str] = None
    prompt_version: Optional[str] = None
    code_version: Optional[str] = None
    input_status: Optional[Dict[str, Any]] = None
    input_snapshot_uri: Optional[str] = None
    # PROPOSAL-0020
    stance_5d: Optional[str] = None
    confidence_5d: Optional[str] = None
    as_of: Optional[str] = None


async def save_report(
    ticker: str,
    company_name: Optional[str],
    report_data: Dict,
    evaluation: Optional[ReportEvaluation] = None,
) -> int:
    """分析レポートを保存し report ID を返す。"""
    ev = evaluation or ReportEvaluation()
    bands = (
        json.dumps({str(p): v for p, v in sorted(ev.forecast_bands.items())})
        if ev.forecast_bands
        else None
    )
    sm = get_sessionmaker()
    async with sm() as session:
        report = Report(
            ticker=ticker,
            company_name=company_name,
            report_data=json.dumps(report_data, ensure_ascii=False),
            trace_id=ev.trace_id,
            llm_model=ev.llm_model,
            stance=ev.stance,
            confidence=ev.confidence,
            base_date=ev.base_date,
            base_close=ev.base_close,
            forecast_horizon_days=ev.forecast_horizon_days,
            forecast_end_date=ev.forecast_end_date,
            forecast_bands=bands,
            run_kind=ev.run_kind,
            panel_version=ev.panel_version,
            prompt_version=ev.prompt_version,
            code_version=ev.code_version,
            input_status=(
                json.dumps(ev.input_status, ensure_ascii=False, sort_keys=True)
                if ev.input_status is not None
                else None
            ),
            input_snapshot_uri=ev.input_snapshot_uri,
            stance_5d=ev.stance_5d,
            confidence_5d=ev.confidence_5d,
            as_of=ev.as_of,
        )
        session.add(report)
        await session.commit()
        await session.refresh(report)
        return int(report.id)


async def get_reports(ticker: str, limit: int = 10) -> List[Dict]:
    """ticker の直近レポートを返す (report_data は JSON 文字列のまま)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(Report)
                .where(Report.ticker == ticker)
                .order_by(Report.created_at.desc(), Report.id.desc())
                .limit(limit)
            )
        ).all()
        return [
            {
                "id": r.id,
                "ticker": r.ticker,
                "company_name": r.company_name,
                "report_data": r.report_data,
                "created_at": r.created_at,
            }
            for r in rows
        ]


def _json_or_none(value: Optional[str]) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


async def list_reports_for_eval(since_id: int = 0, limit: int = 100) -> List[Dict]:
    """評価サービス向けに、id が ``since_id`` より大きいレポートを古い順に返す (PROPOSAL-0018)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(Report).where(Report.id > since_id).order_by(Report.id).limit(limit)
            )
        ).all()
    out: List[Dict] = []
    for r in rows:
        data = _json_or_none(r.report_data) or {}
        bands = _json_or_none(r.forecast_bands)
        out.append(
            {
                "id": r.id,
                "ticker": r.ticker,
                "company_name": r.company_name,
                "created_at": r.created_at,
                "report_text": data.get("report_text") if isinstance(data, dict) else None,
                "trace_id": r.trace_id,
                "llm_model": r.llm_model,
                "stance": r.stance,
                "confidence": r.confidence,
                "base_date": r.base_date,
                "base_close": r.base_close,
                "forecast_horizon_days": r.forecast_horizon_days,
                "forecast_end_date": r.forecast_end_date,
                "forecast_bands": bands,
                "run_kind": r.run_kind,
                "panel_version": r.panel_version,
                "prompt_version": r.prompt_version,
                "code_version": r.code_version,
                "input_status": _json_or_none(r.input_status),
                "stance_5d": r.stance_5d,
                "confidence_5d": r.confidence_5d,
                "as_of": r.as_of,
            }
        )
    return out


async def list_reports_by_tag(panel_version: str) -> List[Dict]:
    """``panel_version`` の印 (段 3 の回など) が付いたレポートを、銘柄ごとに最新の 1 件ずつ返す。"""
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(Report).where(Report.panel_version == panel_version).order_by(Report.id)
            )
        ).all()
    latest: Dict[str, Report] = {}
    for r in rows:
        latest[r.ticker] = r
    out: List[Dict] = []
    for r in latest.values():
        data = _json_or_none(r.report_data) or {}
        out.append(
            {
                "id": r.id,
                "ticker": r.ticker,
                "company_name": r.company_name,
                "run_kind": r.run_kind,
                "stance": r.stance,
                "confidence": r.confidence,
                "report_text": data.get("report_text") if isinstance(data, dict) else None,
            }
        )
    return out


# ---------------------------------------------------------------------------
# watchlist (ユーザー別マイリスト, PROPOSAL-0012)
# ---------------------------------------------------------------------------


async def add_watchlist_item(
    user_id: str, ticker: str, name: Optional[str] = None
) -> bool:
    """マイリストに 1 銘柄追加。既に存在すれば False (冪等)、追加できたら True。"""
    sm = get_sessionmaker()
    async with sm() as session:
        exists = await session.scalar(
            select(WatchlistItem.id).where(
                WatchlistItem.user_id == user_id, WatchlistItem.ticker == ticker
            )
        )
        if exists is not None:
            return False
        session.add(WatchlistItem(user_id=user_id, ticker=ticker, name=name))
        await session.commit()
        return True


async def remove_watchlist_item(user_id: str, ticker: str) -> bool:
    """マイリストから 1 銘柄削除。削除できたら True、不在なら False。"""
    sm = get_sessionmaker()
    async with sm() as session:
        row = await session.scalar(
            select(WatchlistItem).where(
                WatchlistItem.user_id == user_id, WatchlistItem.ticker == ticker
            )
        )
        if row is None:
            return False
        await session.delete(row)
        await session.commit()
        return True


async def get_watchlist(user_id: str) -> List[Dict[str, Any]]:
    """ユーザーのマイリストを新しい順で返す。"""
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(WatchlistItem)
                .where(WatchlistItem.user_id == user_id)
                .order_by(WatchlistItem.created_at.desc(), WatchlistItem.id.desc())
            )
        ).all()
        return [
            {"ticker": r.ticker, "name": r.name, "created_at": r.created_at}
            for r in rows
        ]


async def count_watchlist(user_id: str) -> int:
    """ユーザーのマイリスト登録件数 (上限チェック用)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        n = await session.scalar(
            select(func.count())
            .select_from(WatchlistItem)
            .where(WatchlistItem.user_id == user_id)
        )
        return int(n or 0)
