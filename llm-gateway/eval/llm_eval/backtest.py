"""段 1 の過去の検証 (PROPOSAL-0020 §3.2・§4.4)。``llm-eval backtest-screen``。

毎月の最後の営業日を基準日として、その日までの価格だけで
1. 平均売買代金の上位 ``universe`` 銘柄を選び (エージェントの毎月のユニバースと同じ決まり)、
2. 段 1 の因子と点数を計算し (stock-factors。エージェントの毎日の点数と同じ計算)、
3. 21 営業日後の TOPIX 比の超過リターンと突き合わせる。

**生き残りの偏り**: 銘柄は今の JPX の一覧 (今上場している銘柄) から選び、業種も今の分類を使う。
上場廃止になった銘柄が抜けるので、成績はよく出すぎる。結果は上限の見積もりとして読む。

日足は ``screen_bars`` に 1 銘柄 1 行で保存し、次からは取り直さない (取得元の負荷とレート制限への配慮)。

**版 2** (``--version s1-v2``、PR3): 値動きの因子に決算の因子を足す。決算の数字はエージェントから取り込んだ
``fundamentals`` の、基準日の前日までに提出された書類だけを使う。時価総額は分割だけを調整した終値
(``screen_split_bars``) で計算する。``--fundamentals-only`` なら、決算の数字を取り込んだ銘柄だけで
ユニバースを作る (標本で検証するとき。版 1 も同じ銘柄で比べる)。
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import numpy as np
import pandas as pd
from sqlalchemy import delete, insert, select
from sqlalchemy.engine import Engine
from stock_factors import (
    FACTOR_NAMES,
    FACTOR_NAMES_V2,
    FUNDAMENTAL_FACTORS,
    MIN_HISTORY,
    VERSION,
    VERSION_V2,
    clean_closes,
    compute_factors,
    compute_fundamental_factors,
    latest_filings,
    read_jpx_list,
    score_factors,
    select_by_trading_value,
    select_top,
    split_factor_since,
)
from stock_factors.fetch import download_bars
from stock_factors.universe import JPX_LIST_URL, VALUE_WINDOW

from llm_eval import fundamentals as fundamentals_store
from llm_eval.prices import TOPIX
from llm_eval.screen_db import screen_bars
from llm_eval.screen_metrics import cross_section, hac_mean, rank_ic

log = logging.getLogger(__name__)

HORIZON = 21
TOP_N = 100
TOP_PER_SECTOR = 15
# 取り込み 1 回 (= 保存 1 回) の銘柄数。途中で止まっても、保存済みの分は次に取り直さない
CHUNK = 100
PAUSE_SEC = 2.0
# 保存した期間が求める期間をこれ以上欠いていれば取り直す (上場が新しい銘柄は始まりが遅くてよい)
COVERAGE_SLACK = timedelta(days=10)
MONTHS_PER_YEAR = 12
# これより銘柄が少ない月 (データの始まり) は数えない
MIN_UNIVERSE = 50

SURVIVORSHIP_NOTE = (
    "銘柄は今の JPX の一覧 (今上場している銘柄) から選び、業種も今の分類を使っている。"
    "上場廃止になった銘柄が抜けるため、成績はよく出すぎる (生き残りの偏り)。上限の見積もりとして読む。"
)

Fetch = Callable[..., tuple[pd.DataFrame, pd.DataFrame]]

_EPOCH = date(1970, 1, 1)


def _encode(close: pd.Series, volume: pd.Series) -> bytes:
    days = np.array([(ts.date() - _EPOCH).days for ts in close.index], dtype=np.int32)
    buf = io.BytesIO()
    np.savez_compressed(
        buf, d=days, c=close.to_numpy(dtype=np.float32), v=volume.reindex(close.index).to_numpy(dtype=np.float32)
    )
    return buf.getvalue()


def _decode(payload: bytes) -> tuple[pd.Series, pd.Series]:
    z = np.load(io.BytesIO(payload))
    idx = pd.to_datetime(z["d"].astype("int64"), unit="D")
    return pd.Series(z["c"], index=idx), pd.Series(z["v"], index=idx)


def _needs_fetch(row: dict | None, start: date, end: date) -> bool:
    if row is None:
        return True
    return row["requested_start"] > start + COVERAGE_SLACK or row["requested_end"] < end - COVERAGE_SLACK


def load_bars(
    engine: Engine,
    tickers: Sequence[str],
    start: date,
    end: date,
    *,
    fetch: Fetch = download_bars,
    chunk: int = CHUNK,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``tickers`` の日足を保存から読み、足りない銘柄だけ取って保存する。値は float32。"""
    tickers = list(dict.fromkeys(tickers))
    with engine.connect() as conn:
        saved = {
            r.ticker: dict(r._mapping)
            for r in conn.execute(
                select(
                    screen_bars.c.ticker, screen_bars.c.requested_start, screen_bars.c.requested_end
                ).where(screen_bars.c.ticker.in_(tickers))
            )
        }
    missing = [t for t in tickers if _needs_fetch(saved.get(t), start, end)]
    log.info("bars: %d saved, %d to fetch", len(tickers) - len(missing), len(missing))
    for i in range(0, len(missing), chunk):
        batch = missing[i : i + chunk]
        close, volume = fetch(batch, start, end, pause=PAUSE_SEC)
        now = datetime.now(UTC)
        rows = []
        for t in batch:
            c = close[t].dropna() if t in close.columns else pd.Series(dtype=float)
            v = volume[t] if t in volume.columns else pd.Series(dtype=float)
            rows.append(
                {
                    "ticker": t,
                    "first_date": c.index[0].date() if len(c) else None,
                    "last_date": c.index[-1].date() if len(c) else None,
                    "n": len(c),
                    "payload": _encode(c, v) if len(c) else None,
                    "requested_start": start,
                    "requested_end": end,
                    "fetched_at": now,
                }
            )
        with engine.begin() as conn:
            conn.execute(delete(screen_bars).where(screen_bars.c.ticker.in_(batch)))
            conn.execute(insert(screen_bars), rows)
        log.info("bars: fetched %d/%d", min(i + chunk, len(missing)), len(missing))
    closes: dict[str, pd.Series] = {}
    volumes: dict[str, pd.Series] = {}
    with engine.connect() as conn:
        for r in conn.execute(
            select(screen_bars.c.ticker, screen_bars.c.payload).where(screen_bars.c.ticker.in_(tickers))
        ):
            if r.payload:
                closes[r.ticker], volumes[r.ticker] = _decode(r.payload)
    close = pd.DataFrame(closes).sort_index()
    volume = pd.DataFrame(volumes).reindex(index=close.index, columns=close.columns)
    window = (close.index >= pd.Timestamp(start)) & (close.index <= pd.Timestamp(end))
    return close.loc[window].astype(np.float32), volume.loc[window].astype(np.float32)


@dataclass(frozen=True)
class Fundamentals:
    """版 2 の決算の因子に要るもの。"""

    filings: pd.DataFrame  # stock-factors の latest_filings に渡す形
    split_close: pd.DataFrame  # 分割だけを調整した終値 (index は日付、列は銘柄)
    splits: pd.DataFrame  # 分割の倍率 (分割のない日は 0)


def fundamental_frame(fund: Fundamentals, day: pd.Timestamp, names: Sequence[str]) -> pd.DataFrame:
    """``day`` の決算の因子と規模 (``day`` の前日までに提出された書類だけを使う)。"""
    latest = latest_filings(fund.filings, day)
    since = pd.to_datetime(latest["submit_date"]) if len(latest) else pd.Series(dtype="datetime64[ns]")
    split = split_factor_since(fund.splits, since.reindex([n for n in names if n in since.index]))
    upto = fund.split_close.loc[:day]
    price = upto.ffill(limit=5).iloc[-1] if len(upto) else pd.Series(dtype=float)
    return compute_fundamental_factors(latest, price.reindex(list(names)), split)


def month_end_positions(index: pd.DatetimeIndex, first: int, last: int) -> list[int]:
    """``first``〜``last`` 行目の中で、各月の最後の営業日の行番号。

    最終行は、翌営業日がまだないので月末かどうか分からず、含めない。
    """
    months = index.to_period("M")
    return [i for i in range(first, min(last, len(index) - 2) + 1) if months[i + 1] != months[i]]


def backtest(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    sectors: pd.Series,
    *,
    universe: int = 1000,
    top_n: int = TOP_N,
    horizon: int = HORIZON,
    bench: str = TOPIX,
    fund: Fundamentals | None = None,
    only: set[str] | None = None,
) -> list[dict[str, Any]]:
    """月ごとの指標の一覧。``close`` には ``bench`` の列も入れておく。

    ``fund`` を渡すと版 2 (決算の因子を足す)。``only`` を渡すと、その銘柄だけでユニバースを作る。
    """
    close = clean_closes(close)
    stocks = [c for c in close.columns if c != bench and (only is None or c in only)]
    names_v = FACTOR_NAMES if fund is None else FACTOR_NAMES_V2
    stock_close, stock_volume = close[stocks], volume.reindex(columns=stocks)
    filled = close.ffill(limit=5)
    rows = []
    for i in month_end_positions(close.index, MIN_HISTORY - 1, len(close) - 1 - horizon):
        lo = i + 1 - MIN_HISTORY
        hist_c = stock_close.iloc[lo : i + 1]
        hist_v = stock_volume.iloc[lo : i + 1]
        picked = select_by_trading_value(hist_c.iloc[-VALUE_WINDOW:], hist_v.iloc[-VALUE_WINDOW:], n=universe)
        names = list(picked.index)
        if len(names) < MIN_UNIVERSE:
            continue
        hist_c = hist_c[names].astype(float)
        hist_v = hist_v[names].astype(float)
        factors = compute_factors(hist_c, hist_v)
        if fund is not None:
            extra = fundamental_frame(fund, close.index[i], names)
            factors = pd.concat([factors, extra], axis=1)
        scored = score_factors(factors[list(names_v)], sectors, neutral=FUNDAMENTAL_FACTORS if fund is not None else ())
        start, end = filled.iloc[i], filled.iloc[i + horizon]
        ret = (end[names] / start[names] - 1).astype(float)
        bench_ret = float(end[bench] / start[bench] - 1)
        excess = ret - bench_ret
        top = select_top(scored["score"], sectors, n=top_n, per_sector=TOP_PER_SECTOR)
        selected = pd.Series(scored.index.isin(top), index=scored.index)
        stats = cross_section(scored["score"], excess, selected)
        stats["factor_ic"] = {name: rank_ic(factors[name], excess) for name in factors.columns}
        if fund is not None:
            stats["fundamental_coverage"] = float(factors["earnings_yield"].notna().mean())
        stats["selected_vs_topix"] = float(excess[top].mean()) if top else None
        stats["base_date"] = close.index[i].date().isoformat()
        stats["universe_size"] = len(names)
        stats["bench_ret"] = bench_ret
        rows.append(stats)
    return rows


def summarize(rows: list[dict[str, Any]], version: str = VERSION) -> dict[str, Any]:
    """月ごとの指標をまとめる。21 営業日先はほぼ翌月末なので、重なりは 1 回分だけ見込む。"""
    if not rows:
        return {"months": 0}
    out: dict[str, Any] = {
        "version": version,
        "months": len(rows),
        "period": [rows[0]["base_date"], rows[-1]["base_date"]],
        "ic": hac_mean([r["ic"] for r in rows], 1),
        "top_bottom": hac_mean([r["top_bottom"] for r in rows], 1),
        "top_decile_excess": hac_mean([r["top_decile_excess"] for r in rows], 1),
        "selected_excess": hac_mean([r["selected_excess"] for r in rows], 1),
        "selected_vs_topix": hac_mean([r["selected_vs_topix"] for r in rows], 1),
        "universe_vs_topix": hac_mean([r["universe_excess"] for r in rows], 1),
    }
    ics = [r["ic"] for r in rows if r["ic"] is not None]
    out["ic_positive_share"] = sum(1 for v in ics if v > 0) / len(ics) if ics else None
    sd = float(np.std(ics, ddof=1)) if len(ics) > 1 else None
    out["ic_ir_annual"] = (out["ic"]["mean"] / sd * np.sqrt(MONTHS_PER_YEAR)) if sd else None
    for key in ("top_decile_excess", "selected_excess", "selected_vs_topix"):
        m = out[key]["mean"]
        out[f"{key}_annualized"] = m * MONTHS_PER_YEAR if m is not None else None
    factor_names = list(dict.fromkeys(name for r in rows for name in (r.get("factor_ic") or {})))
    out["factor_ic"] = {
        name: hac_mean([(r["factor_ic"] or {}).get(name) for r in rows], 1)["mean"] for name in factor_names
    }
    # 期間を前半と後半に分けた IC (固定の重みなので学習はしないが、時期による違いを見る)
    half = len(rows) // 2
    out["ic_halves"] = [
        hac_mean([r["ic"] for r in part], 1) | {"period": [part[0]["base_date"], part[-1]["base_date"]]}
        for part in (rows[:half], rows[half:])
        if part
    ]
    coverage = [r["fundamental_coverage"] for r in rows if r.get("fundamental_coverage") is not None]
    if coverage:
        out["fundamental_coverage"] = round(float(np.mean(coverage)), 3)
    by_year: dict[str, list[float]] = {}
    for r in rows:
        if r["ic"] is not None:
            by_year.setdefault(r["base_date"][:4], []).append(r["ic"])
    out["ic_by_year"] = {y: round(float(np.mean(v)), 4) for y, v in sorted(by_year.items())}
    out["survivorship_bias"] = True
    out["note"] = SURVIVORSHIP_NOTE
    return out


def fetch_jpx_list(url: str = JPX_LIST_URL) -> bytes:
    resp = httpx.get(url, timeout=60, follow_redirects=True)
    resp.raise_for_status()
    return resp.content


def run_backtest(
    engine: Engine,
    *,
    years: int = 10,
    universe: int = 1000,
    today: date | None = None,
    jpx_list: bytes | None = None,
    fetch: Fetch = download_bars,
    version: str = VERSION,
    fundamentals_only: bool = False,
    split_fetch: Callable[..., tuple[pd.DataFrame, ...]] | None = None,
) -> dict[str, Any]:
    if version not in (VERSION, VERSION_V2):
        raise ValueError(f"版は {VERSION} か {VERSION_V2}: {version}")
    today = today or date.today()
    as_of, listings = read_jpx_list(jpx_list if jpx_list is not None else fetch_jpx_list())
    tickers = [x.ticker for x in listings]
    sectors = pd.Series({x.ticker: x.sector33 for x in listings})
    # 因子に要る 1 年分と、最後の回の 21 営業日先までを含める
    start = today - timedelta(days=int(365.25 * (years + 1)) + 30)
    close, volume = load_bars(engine, [*tickers, TOPIX], start, today, fetch=fetch)
    if TOPIX not in close.columns:
        raise RuntimeError("TOPIX (1306.T) の日足を取得できませんでした")
    first_base = pd.Timestamp(today - timedelta(days=int(365.25 * years)))
    fund, only = None, None
    if version == VERSION_V2 or fundamentals_only:
        filings = fundamentals_store.load_filings(engine)
        if filings.empty:
            raise RuntimeError("決算の数字がありません (llm-eval screen で取り込む)")
        only = set(filings["ticker"]) if fundamentals_only else None
        if version == VERSION_V2:
            names = sorted(set(filings["ticker"]) & set(close.columns))
            kwargs = {"fetch": split_fetch} if split_fetch is not None else {}
            split_close, splits = fundamentals_store.load_split_bars(engine, names, start, today, **kwargs)
            fund = Fundamentals(filings, split_close, splits)
    rows = [
        r
        for r in backtest(close, volume, sectors, universe=universe, fund=fund, only=only)
        if pd.Timestamp(r["base_date"]) >= first_base
    ]
    result = summarize(rows, version)
    result["fundamentals_only"] = fundamentals_only
    result["listings"] = {"as_of": as_of.isoformat() if as_of else None, "count": len(listings)}
    result["bars"] = {"tickers": int(close.shape[1]), "days": int(close.shape[0])}
    result["monthly"] = [
        {k: r[k] for k in ("base_date", "ic", "top_bottom", "selected_vs_topix", "universe_size")} for r in rows
    ]
    return result


def dumps(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=float)
