"""外乱のタグ付けと、大きな外れの要因の分類 (PROPOSAL-0018 §4.6)。

しきい値で決める粗い分類で、要因を言い当てるものではない。
個別のニュースを検索して要因を 1 行で記録する処理は PR3 で足す (今は要因不明を unknown とする)。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date

import numpy as np
import pandas as pd

from llm_eval.calendar import macro_events_between
from llm_eval.prices import Actions

TAIL = 0.10  # 過去の分布の上下 10%
VOL_PCTL = 0.90  # 実現変動率の 90 パーセンタイル
FX_MOVE = 0.05  # USD/JPY の ±5%
LARGE_DIVIDEND = 0.03  # 基準日の終値の 3% を超える配当落ち
HISTORY_YEARS_TAIL = 3
HISTORY_DAYS_VOL = 252


@dataclass(frozen=True)
class Disturbance:
    market: bool
    sector: bool | None
    earnings: bool | None
    macro: bool
    fx: bool | None
    corporate_action: bool
    detail: dict = field(default_factory=dict)


def rolling_returns(closes: pd.Series, horizon: int) -> np.ndarray:
    """終値から、重なりを許した ``horizon`` 日リターンの列。"""
    values = closes.to_numpy(dtype=float)
    if len(values) <= horizon:
        return np.array([])
    return values[horizon:] / values[:-horizon] - 1


def in_tails(value: float, history: np.ndarray, tail: float = TAIL) -> bool:
    if len(history) < 20:
        return False
    lo, hi = np.quantile(history, [tail, 1 - tail])
    return bool(value <= lo or value >= hi)


def realized_vol_shock(window: pd.Series, history: pd.Series, horizon: int) -> bool:
    """期間中の日次の変動率が、過去 1 年の同じ長さの期間の 90 パーセンタイルを超えるか。"""
    win = window.pct_change().dropna()
    hist = history.pct_change().dropna()
    if len(win) < 2 or len(hist) < horizon * 2:
        return False
    rolling = hist.rolling(horizon).std().dropna()
    return bool(win.std() > np.quantile(rolling, VOL_PCTL))


def tag(
    *,
    base_date: date,
    end_date: date,
    horizon: int,
    base_close: float,
    ret_bench: float,
    bench_hist: pd.Series,
    bench_window: pd.Series,
    sector_excess: float | None,
    sector_excess_hist: np.ndarray | None,
    earnings_dates: list[date] | None,
    fx_change: float | None,
    actions: Actions,
) -> Disturbance:
    bench_tail = in_tails(ret_bench, rolling_returns(bench_hist, horizon))
    vol_shock = realized_vol_shock(bench_window, bench_hist.iloc[-HISTORY_DAYS_VOL:], horizon)
    sector = None
    if sector_excess is not None and sector_excess_hist is not None:
        sector = in_tails(sector_excess, sector_excess_hist)
    earnings = None
    in_window: list[str] = []
    if earnings_dates is not None:
        in_window = [d.isoformat() for d in earnings_dates if base_date < d <= end_date]
        earnings = bool(in_window)
    big_divs = [(d.isoformat(), v) for d, v in actions.dividends if v / base_close > LARGE_DIVIDEND]
    macro = macro_events_between(base_date, end_date)
    return Disturbance(
        market=bench_tail or vol_shock,
        sector=sector,
        earnings=earnings,
        macro=bool(macro),
        fx=None if fx_change is None else abs(fx_change) > FX_MOVE,
        corporate_action=bool(actions.splits or big_divs),
        detail={
            "market_tail": bench_tail,
            "market_vol_shock": vol_shock,
            "earnings_dates": in_window,
            "macro_events": macro,
            "fx_change": fx_change,
            "splits": [d.isoformat() for d in actions.splits],
            "large_dividends": big_divs,
        },
    )


def primary_cause(dist: Disturbance, parts: dict[str, float]) -> str:
    """予測帯を外れた分析の主な要因。リターンの 3 つの部分のうち絶対値が最大のものから決める。

    市場の部分が最大なら market、業種なら sector。個別の部分が最大なら、決算・コーポレートアクションの
    タグがあればそれを、なければ unknown (個別のニュースなど。モデル側を疑う材料) とする。
    """
    top = max(("market", "sector", "idio"), key=lambda k: abs(parts.get(k, 0.0)))
    if top in ("market", "sector"):
        return top
    if dist.earnings:
        return "earnings"
    if dist.corporate_action:
        return "corporate_action"
    return "unknown"


def as_dict(dist: Disturbance) -> dict:
    return asdict(dist)
