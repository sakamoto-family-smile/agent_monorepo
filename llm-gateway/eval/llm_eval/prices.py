"""市場データの取得 (PROPOSAL-0018 §3.2「データの取得元」)。

採点に使うのは調整後の終値。調整後の値は配当や分割のたびに過去の分まで書き換わるので、
採点のたびに取り直し、同じ実行の中ではメモリに持って使い回す。取得した値は `prices` に記録として残す。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

import pandas as pd
from sqlalchemy import delete, insert
from sqlalchemy.engine import Engine

from llm_eval.db import prices as prices_table

log = logging.getLogger(__name__)

# 前後 11 日の中央値からこれ以上離れた終値は、取得元の誤り (分割の調整漏れなど) として除く。
# 例: 1306.T の 2026-03 の 10 分割で、2 日分だけ 1/10 の値が返ってくる
OUTLIER_WINDOW = 11
OUTLIER_RATIO = (0.6, 1.6)

TOPIX = "1306.T"  # TOPIX 連動 ETF。指数そのものは安定して取れないので代用する
SP500 = "^GSPC"
USDJPY = "JPY=X"


@dataclass(frozen=True)
class Actions:
    splits: tuple[date, ...] = ()
    dividends: tuple[tuple[date, float], ...] = ()  # (権利落ち日, 1 株あたりの額)


class MarketData(Protocol):
    def closes(self, ticker: str, start: date, end: date) -> pd.Series:
        """``start``〜``end`` (両端を含む) の調整後の終値。index は ``date``。取れなければ空。"""

    def earnings_dates(self, ticker: str) -> list[date] | None:
        """決算発表日 (過去・予定)。取れなければ None。"""

    def actions(self, ticker: str, start: date, end: date) -> Actions: ...


@dataclass
class YFinanceData:
    """yfinance から取る。同じ銘柄は 1 回の実行で 1 度だけ取りに行く。"""

    history_start: date
    engine: Engine | None = None
    _closes: dict[str, pd.Series] = field(default_factory=dict)
    _raw: dict[str, pd.DataFrame] = field(default_factory=dict)

    def _history(self, ticker: str) -> pd.DataFrame:
        if ticker not in self._raw:
            import yfinance as yf

            df = yf.Ticker(ticker).history(
                start=self.history_start.isoformat(),
                end=(date.today() + timedelta(days=1)).isoformat(),
                auto_adjust=True,
                actions=True,
            )
            if not df.empty:
                df.index = [ts.date() for ts in df.index]
                df = drop_outliers(df, ticker)
            self._raw[ticker] = df
            self._record(ticker, df)
        return self._raw[ticker]

    def _record(self, ticker: str, df: pd.DataFrame) -> None:
        if self.engine is None or df.empty:
            return
        now = datetime.now(UTC)
        rows = [
            {"ticker": ticker, "date": d, "close": float(c), "fetched_at": now}
            for d, c in df["Close"].items()
            if pd.notna(c)
        ]
        with self.engine.begin() as conn:
            conn.execute(delete(prices_table).where(prices_table.c.ticker == ticker))
            conn.execute(insert(prices_table), rows)

    def closes(self, ticker: str, start: date, end: date) -> pd.Series:
        df = self._history(ticker)
        if df.empty:
            return pd.Series(dtype=float)
        s = df["Close"].dropna()
        return s[(s.index >= start) & (s.index <= end)]

    def earnings_dates(self, ticker: str) -> list[date] | None:
        import yfinance as yf

        try:
            df = yf.Ticker(ticker).get_earnings_dates(limit=24)
        except Exception as exc:  # noqa: BLE001 - yfinance は失敗の型が一定しない
            log.warning("earnings dates unavailable for %s: %s", ticker, exc)
            return None
        if df is None or df.empty:
            return None
        return sorted({ts.date() for ts in df.index})

    def actions(self, ticker: str, start: date, end: date) -> Actions:
        df = self._history(ticker)
        if df.empty:
            return Actions()
        window = df[(df.index > start) & (df.index <= end)]
        splits = tuple(d for d, v in window.get("Stock Splits", pd.Series(dtype=float)).items() if v)
        divs = tuple(
            (d, float(v)) for d, v in window.get("Dividends", pd.Series(dtype=float)).items() if v
        )
        return Actions(splits=splits, dividends=divs)


def drop_outliers(df: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """前後の中央値から大きく離れた終値の行を除く。"""
    close = df["Close"]
    median = close.rolling(OUTLIER_WINDOW, center=True, min_periods=3).median()
    ratio = close / median
    bad = (ratio < OUTLIER_RATIO[0]) | (ratio > OUTLIER_RATIO[1])
    if bad.any():
        log.warning("%s: dropped %d suspicious closes: %s", ticker, int(bad.sum()), list(close.index[bad]))
    return df[~bad]


def daily_returns(closes: pd.Series) -> pd.Series:
    return closes.pct_change().dropna()
