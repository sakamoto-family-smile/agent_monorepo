"""始値・終値の取得と保存 (PROPOSAL-0019 §4.3 `bars`)。

調整後の値は配当や分割のたびに過去の分まで書き換わるので、毎回取り直して置き換える。
取得は stock-factors の ``download_bars`` (100 銘柄ずつ、間をあけて取る) を使う。
取得元の誤りは 0018 と同じく、前後 11 日の終値の中央値から大きく離れた日を除く。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime

import pandas as pd
from sqlalchemy import delete, insert, select
from sqlalchemy.engine import Engine
from stock_factors import clean_closes
from stock_factors.fetch import download_bars

from llm_eval.sim.db import bars as bars_table
from llm_eval.sim.db import ensure_tables
from llm_eval.sim.engine import Bars

log = logging.getLogger(__name__)

Fetch = Callable[..., tuple[pd.DataFrame, ...]]


def to_bars(opened: pd.DataFrame, close: pd.DataFrame) -> Bars:
    """``download_bars(fields=("Open", "Close"))`` の結果を銘柄ごとの表にする。誤りとみられる日は除く。"""
    if close.empty:
        return {}
    cleaned = clean_closes(close)
    out: Bars = {}
    for ticker in close.columns:
        frame = pd.DataFrame(
            {"open": opened.get(ticker), "close": cleaned[ticker]}, index=close.index
        )
        bad = cleaned[ticker].isna() & close[ticker].notna()
        if bad.any():
            log.warning("%s: dropped %d suspicious bars", ticker, int(bad.sum()))
        frame = frame[~bad].dropna(how="all")
        # 始値が終値の中央値から大きく離れた日も、始値だけ捨てる (約定させない)
        ratio = frame["open"] / frame["close"].rolling(11, center=True, min_periods=3).median()
        frame.loc[(ratio < 0.6) | (ratio > 1.6), "open"] = float("nan")
        frame.index = [ts.date() for ts in pd.to_datetime(frame.index)]
        if not frame.empty:
            out[ticker] = frame
    return out


def refresh(
    engine: Engine, tickers: Sequence[str], start: date, end: date, fetch: Fetch | None = None
) -> Bars:
    """取り直して `bars` を置き換え、銘柄ごとの表を返す。取れなかった銘柄は前回の値を使う。"""
    ensure_tables(engine)
    fetch = fetch or download_bars
    opened, close = fetch(list(tickers), start, end, fields=("Open", "Close"))
    fresh = to_bars(opened, close)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for ticker, frame in fresh.items():
            conn.execute(delete(bars_table).where(bars_table.c.ticker == ticker))
            rows = [
                {
                    "ticker": ticker,
                    "date": d,
                    "open": None if pd.isna(r.open) else float(r.open),
                    "close": None if pd.isna(r.close) else float(r.close),
                    "fetched_at": now,
                }
                for d, r in frame.iterrows()
            ]
            if rows:
                conn.execute(insert(bars_table), rows)
    missing = [t for t in tickers if t not in fresh]
    if missing:
        log.warning("bars unavailable, using stored values: %s", missing)
        fresh.update(load(engine, missing))
    return fresh


def load(engine: Engine, tickers: Sequence[str]) -> Bars:
    ensure_tables(engine)
    with engine.connect() as conn:
        rows = conn.execute(select(bars_table).where(bars_table.c.ticker.in_(list(tickers)))).all()
    if not rows:
        return {}
    df = pd.DataFrame([dict(r._mapping) for r in rows])
    out: Bars = {}
    for ticker, g in df.groupby("ticker"):
        frame = g.set_index("date")[["open", "close"]].sort_index()
        frame.index = [d if isinstance(d, date) else pd.Timestamp(d).date() for d in frame.index]
        out[str(ticker)] = frame.astype(float)
    return out
