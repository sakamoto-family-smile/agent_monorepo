"""21 営業日後の採点 (PROPOSAL-0018 §4.3・§4.6)。

方向は TOPIX 比 (米国株は S&P500 比) を主、絶対リターンと個別部分を副に採点する。
予測帯は実績が P10〜P90・P25〜P75 に入ったか、PIT、CRPS の近似 (ランダムウォークとの比較) を出す。
価格は調整後の終値で比べ、予測帯 (調整前の価格) とは「基準日の終値 × (1 + 実績のリターン)」で比べる。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from importlib import resources
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import insert, select, update
from sqlalchemy.engine import Engine

from llm_eval import disturbance, metrics
from llm_eval.calendar import NYSE, TSE, market_for_ticker
from llm_eval.db import disturbances, outcomes, report_snapshots
from llm_eval.prices import SP500, TOPIX, USDJPY, MarketData

log = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
HISTORY_DAYS = 252  # σ・β を推定する過去 1 年
HISTORY_YEARS = 3  # ブライアーのベースラインと外乱のしきい値に使う過去 3 年
MIN_HISTORY = 60
BAND_LEVELS = (10, 25, 50, 75, 90)
# 引け後に採点する。TSE は 15:30 の大引け、NYSE は日本時間の翌朝 6:00 (夏時間 5:00) の引け
_TSE_READY = time(16, 0)
_NYSE_READY = time(7, 0)


class NotReady(Exception):
    """実績の終値がまだ取れない。翌日に回す。"""


class Unscorable(Exception):
    """採点に要るデータが足りず、待っても採点できない。"""


@lru_cache(maxsize=1)
def sector_map() -> dict[str, str]:
    raw = json.loads(resources.files("llm_eval.resources").joinpath("sectors.json").read_text())
    return dict(raw["tickers"])


def benchmark_for(ticker: str) -> str:
    return TOPIX if market_for_ticker(ticker) == TSE else SP500


def is_due(end_date: date, market: str, now: datetime) -> bool:
    """終値が確定していて、採点してよいか。"""
    local = now.astimezone(JST)
    today = local.date()
    if market == NYSE:
        ready_day = end_date + timedelta(days=1)
        return today > ready_day or (today == ready_day and local.time() >= _NYSE_READY)
    return today > end_date or (today == end_date and local.time() >= _TSE_READY)


@dataclass(frozen=True)
class Series3:
    """銘柄・ベンチマーク・業種 ETF の終値 (同じ日付にそろえたもの)。"""

    stock: pd.Series
    bench: pd.Series
    sector: pd.Series | None


def _close_on(series: pd.Series, day: date, *, end: bool) -> float:
    upto = series[series.index <= day]
    if upto.empty:
        raise Unscorable(f"no close on or before {day}")
    if end and series.index.max() < day:
        raise NotReady(f"close for {day} not yet available")
    return float(upto.iloc[-1])


def _period_return(series: pd.Series, start: date, end: date) -> float:
    return _close_on(series, end, end=True) / _close_on(series, start, end=False) - 1


def _aligned_daily(stock: pd.Series, bench: pd.Series, upto: date, days: int) -> pd.DataFrame:
    df = pd.concat({"s": stock, "b": bench}, axis=1).dropna()
    df = df[df.index <= upto]
    rets = df.pct_change().dropna()
    return rets.iloc[-days:]


def _bands(snapshot: dict[str, Any]) -> dict[float, float] | None:
    """予測帯の最終日の価格を、基準日の終値に対する比にする (キーは 0.1 などの分位)。"""
    raw = snapshot.get("bands")
    if not raw:
        return None
    bands = json.loads(raw) if isinstance(raw, str) else raw
    base = snapshot["base_close"]
    out = {int(p) / 100: float(v) / base for p, v in bands.items() if int(p) in BAND_LEVELS}
    return out or None


def score_report(
    snapshot: dict[str, Any], data: MarketData, k: float
) -> tuple[dict[str, Any], dict[str, Any]]:
    """1 件を採点し、(outcomes の行, disturbances の行) を返す。"""
    ticker = snapshot["ticker"]
    base_date: date = snapshot["base_date"]
    end_date: date = snapshot["end_date"]
    horizon = snapshot.get("horizon_days") or 21
    bench_ticker = benchmark_for(ticker)
    sector_ticker = sector_map().get(ticker)
    hist_start = base_date - timedelta(days=365 * HISTORY_YEARS + 30)

    stock = data.closes(ticker, hist_start, end_date)
    bench = data.closes(bench_ticker, hist_start, end_date)
    if stock.empty or bench.empty:
        raise NotReady(f"no prices for {ticker} or {bench_ticker}")
    sector = data.closes(sector_ticker, hist_start, end_date) if sector_ticker else None
    if sector is not None and sector.empty:
        sector = None

    ret_abs = _period_return(stock, base_date, end_date)
    ret_bench = _period_return(bench, base_date, end_date)
    ret_sector = _period_return(sector, base_date, end_date) if sector is not None else None

    daily = _aligned_daily(stock, bench, base_date, HISTORY_DAYS)
    if len(daily) < MIN_HISTORY:
        raise Unscorable(f"only {len(daily)} days of history before {base_date}")
    b = metrics.beta(daily["s"], daily["b"])
    sigma_rel = float((daily["s"] - daily["b"]).std())
    sigma_abs = float(daily["s"].std())
    idio_daily = daily["s"] - b * daily["b"]
    if sector is not None:
        sec = sector.pct_change().reindex(daily.index)
        idio_daily = idio_daily - (sec - daily["b"]).fillna(0.0)
    sigma_idio = float(idio_daily.std())

    parts = metrics.decompose(ret_abs, ret_bench, b, ret_sector)
    excess = ret_abs - ret_bench
    band_rel = metrics.neutral_band(k, sigma_rel, horizon)
    band_abs = metrics.neutral_band(k, sigma_abs, horizon)
    band_idio = metrics.neutral_band(k, sigma_idio, horizon)
    actual_rel = metrics.classify(excess, band_rel)
    actual_abs = metrics.classify(ret_abs, band_abs)
    actual_idio = metrics.classify(parts["idio"], band_idio)

    stance = snapshot.get("stance")
    hist = pd.concat({"s": stock, "b": bench}, axis=1).dropna()
    hist = hist[hist.index <= base_date]
    hist_excess = list(
        disturbance.rolling_returns(hist["s"], horizon) - disturbance.rolling_returns(hist["b"], horizon)
    )
    brier_model = brier_base = None
    if stance in metrics.STANCES:
        brier_model = metrics.brier(metrics.stance_probs(stance, snapshot.get("confidence")), actual_rel)
        brier_base = metrics.brier(metrics.class_frequencies(hist_excess, band_rel), actual_rel)

    bands = _bands(snapshot)
    actual_ratio = 1 + ret_abs
    band_hit_80 = band_hit_50 = pit = crps_model = crps_base = None
    if bands:
        band_hit_80 = metrics.in_band(bands, 0.10, 0.90, actual_ratio)
        band_hit_50 = metrics.in_band(bands, 0.25, 0.75, actual_ratio)
        pit = metrics.pit(bands, actual_ratio)
        crps_model = metrics.quantile_score(bands, actual_ratio)
        rw = metrics.random_walk_quantiles(list(bands), float(np.log1p(daily["s"]).std()), horizon)
        crps_base = metrics.quantile_score(rw, actual_ratio)

    dist = _disturbance(snapshot, data, horizon, ret_bench, bench, sector, ret_sector)
    cause = None
    if band_hit_80 is False:
        cause = disturbance.primary_cause(dist, parts)

    outcome = {
        "report_id": snapshot["report_id"],
        "scored_at": datetime.now(UTC),
        "benchmark": bench_ticker,
        "sector_etf": sector_ticker if sector is not None else None,
        "end_close": snapshot["base_close"] * actual_ratio,
        "ret_abs": ret_abs,
        "ret_bench": ret_bench,
        "ret_sector": ret_sector,
        "beta": b,
        "part_market": parts["market"],
        "part_sector": parts["sector"],
        "part_idio": parts["idio"],
        "k": k,
        "band_rel": band_rel,
        "band_abs": band_abs,
        "band_idio": band_idio,
        "actual_rel": actual_rel,
        "actual_abs": actual_abs,
        "actual_idio": actual_idio,
        "hit_rel": None if stance not in metrics.STANCES else stance == actual_rel,
        "hit_abs": None if stance not in metrics.STANCES else stance == actual_abs,
        "hit_idio": None if stance not in metrics.STANCES else stance == actual_idio,
        "band_hit_80": band_hit_80,
        "band_hit_50": band_hit_50,
        "pit": pit,
        "brier_model": brier_model,
        "brier_base": brier_base,
        "crps_model": crps_model,
        "crps_base": crps_base,
        "langfuse_posted": False,
    }
    dist_row = {
        "report_id": snapshot["report_id"],
        "market": dist.market,
        "sector": dist.sector,
        "earnings": dist.earnings,
        "macro": dist.macro,
        "fx": dist.fx,
        "corporate_action": dist.corporate_action,
        "primary_cause": cause,
        "detail": json.dumps(dist.detail, ensure_ascii=False, default=str),
    }
    return outcome, dist_row


def _disturbance(
    snapshot: dict[str, Any],
    data: MarketData,
    horizon: int,
    ret_bench: float,
    bench: pd.Series,
    sector: pd.Series | None,
    ret_sector: float | None,
) -> disturbance.Disturbance:
    ticker = snapshot["ticker"]
    base_date: date = snapshot["base_date"]
    end_date: date = snapshot["end_date"]
    bench_hist = bench[bench.index <= base_date]
    bench_window = bench[(bench.index >= base_date) & (bench.index <= end_date)]

    sector_excess = sector_excess_hist = None
    if sector is not None and ret_sector is not None:
        sector_excess = ret_sector - ret_bench
        both = pd.concat({"x": sector, "b": bench}, axis=1).dropna()
        both = both[both.index <= base_date]
        sector_excess_hist = disturbance.rolling_returns(both["x"], horizon) - disturbance.rolling_returns(
            both["b"], horizon
        )

    fx_change = None
    fx = data.closes(USDJPY, base_date - timedelta(days=10), end_date)
    if not fx.empty:
        try:
            fx_change = _period_return(fx, base_date, end_date)
        except (NotReady, Unscorable):
            fx_change = None

    return disturbance.tag(
        base_date=base_date,
        end_date=end_date,
        horizon=horizon,
        base_close=snapshot["base_close"],
        ret_bench=ret_bench,
        bench_hist=bench_hist,
        bench_window=bench_window,
        sector_excess=sector_excess,
        sector_excess_hist=sector_excess_hist,
        earnings_dates=data.earnings_dates(ticker),
        fx_change=fx_change,
        actions=data.actions(ticker, base_date, end_date),
    )


def score_due(engine: Engine, data: MarketData, k: float, now: datetime | None = None) -> dict[str, int]:
    """採点日が過ぎた pending のレポートをすべて採点する。件数を状態ごとに返す。"""
    now = now or datetime.now(UTC)
    with engine.connect() as conn:
        pending = [
            dict(r._mapping)
            for r in conn.execute(
                select(report_snapshots).where(report_snapshots.c.score_status == "pending")
            )
        ]
    counts = {"scored": 0, "not_ready": 0, "unscorable": 0, "error": 0, "not_due": 0}
    for snap in pending:
        if not is_due(snap["end_date"], market_for_ticker(snap["ticker"]), now):
            counts["not_due"] += 1
            continue
        try:
            outcome, dist_row = score_report(snap, data, k)
        except NotReady as exc:
            _mark(engine, snap, "pending", str(exc))
            counts["not_ready"] += 1
            continue
        except Unscorable as exc:
            _mark(engine, snap, "unscorable", str(exc))
            counts["unscorable"] += 1
            continue
        except Exception as exc:
            log.exception("scoring failed for report %s", snap["report_id"])
            _mark(engine, snap, "pending", f"{type(exc).__name__}: {exc}"[:200])
            counts["error"] += 1
            continue
        with engine.begin() as conn:
            conn.execute(insert(outcomes).values(**outcome))
            conn.execute(insert(disturbances).values(**dist_row))
            conn.execute(
                update(report_snapshots)
                .where(report_snapshots.c.report_id == snap["report_id"])
                .values(score_status="scored", score_note=None)
            )
        counts["scored"] += 1
    log.info("scoring: %s", counts)
    return counts


def _mark(engine: Engine, snap: dict[str, Any], status: str, note: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(report_snapshots)
            .where(report_snapshots.c.report_id == snap["report_id"])
            .values(
                score_status=status,
                score_note=note,
                score_attempts=(snap.get("score_attempts") or 0) + 1,
            )
        )
