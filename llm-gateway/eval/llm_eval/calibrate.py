"""中立の幅の k を決める (PROPOSAL-0018 §4.3)。

固定パネルの銘柄の過去の 21 営業日の超過リターン (銘柄 − TOPIX) を、その時点までの過去 1 年の
σ_rel·√21 で割って標準化し、|z| の 1/3 分位を k とする。こうすると過去の実績が
強気・中立・弱気にほぼ 3 等分される。先読みしないよう、σ_rel は各時点より前のデータだけで推定する。
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd

from llm_eval.prices import TOPIX, MarketData

HORIZON = 21
WINDOW = 252
NEUTRAL_SHARE = 1 / 3


def standardized_excess(stock: pd.Series, bench: pd.Series, horizon: int = HORIZON) -> list[float]:
    """重ならない ``horizon`` 日ごとの、標準化した超過リターン。"""
    df = pd.concat({"s": stock, "b": bench}, axis=1).dropna()
    rets = df.pct_change().dropna()
    values = df.to_numpy(dtype=float)
    out: list[float] = []
    for t in range(WINDOW + 1, len(values) - horizon, horizon):
        past = rets.iloc[t - 1 - WINDOW : t - 1]
        sigma = float((past["s"] - past["b"]).std())
        if sigma == 0 or math.isnan(sigma):
            continue
        excess = (values[t + horizon, 0] / values[t, 0]) - (values[t + horizon, 1] / values[t, 1])
        out.append(excess / (sigma * math.sqrt(horizon)))
    return out


def calibrate_k(data: MarketData, tickers: list[str], years: int = 4, today: date | None = None) -> dict:
    today = today or date.today()
    start = today - timedelta(days=365 * years)
    bench = data.closes(TOPIX, start, today)
    z: list[float] = []
    per_ticker: dict[str, int] = {}
    for t in tickers:
        values = standardized_excess(data.closes(t, start, today), bench)
        per_ticker[t] = len(values)
        z.extend(values)
    if not z:
        raise RuntimeError("no history to calibrate k")
    abs_z = np.abs(np.asarray(z))
    k = float(np.quantile(abs_z, NEUTRAL_SHARE))
    shares = {
        "bullish": float(np.mean(np.asarray(z) > k)),
        "neutral": float(np.mean(abs_z <= k)),
        "bearish": float(np.mean(np.asarray(z) < -k)),
    }
    return {"k": round(k, 2), "n": len(z), "shares": shares, "per_ticker": per_ticker}
