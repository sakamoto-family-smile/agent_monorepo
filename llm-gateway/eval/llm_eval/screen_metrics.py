"""多段の絞り込みの採点の統計 (PROPOSAL-0020 §4.4)。外部に触れない純粋な関数だけを置く。"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import pandas as pd

# 上位・下位の割合 (10%)
DECILE = 0.1
# IC を計算するのに要る銘柄数
MIN_NAMES = 30


def rank_ic(score: pd.Series, ret: pd.Series) -> float | None:
    """点数とリターンの順位相関 (Spearman)。scipy を入れないので、順位を取ってから相関を取る。"""
    df = pd.concat({"s": score, "r": ret}, axis=1).dropna()
    if len(df) < MIN_NAMES or df["s"].nunique() < 2 or df["r"].nunique() < 2:
        return None
    return float(np.corrcoef(df["s"].rank(), df["r"].rank())[0, 1])


def cross_section(score: pd.Series, excess: pd.Series, selected: pd.Series | None = None) -> dict:
    """1 回分 (1 つの基準日) の指標。``excess`` は TOPIX 比の超過リターン。"""
    df = pd.concat({"s": score, "x": excess}, axis=1).dropna()
    out: dict = {"n": len(df), "ic": rank_ic(df["s"], df["x"])}
    if len(df) < MIN_NAMES:
        return {**out, "top_decile_excess": None, "bottom_decile_excess": None, "top_bottom": None,
                "selected_excess": None, "universe_excess": None}
    k = max(1, round(len(df) * DECILE))
    ordered = df.sort_values("s", ascending=False)
    mean = float(df["x"].mean())
    top = float(ordered["x"].iloc[:k].mean())
    bottom = float(ordered["x"].iloc[-k:].mean())
    sel = None
    if selected is not None:
        picked = df.index.intersection(selected[selected.astype(bool)].index)
        if len(picked):
            sel = float(df.loc[picked, "x"].mean()) - mean
    return {
        **out,
        "top_decile_excess": top - mean,
        "bottom_decile_excess": bottom - mean,
        "top_bottom": top - bottom,
        "selected_excess": sel,
        "universe_excess": mean,
    }


def hac_mean(values: Sequence[float | None], lags: int) -> dict:
    """平均と、Newey–West の分散で求めた 95% 信頼区間。

    21 営業日先のリターンを毎週の回で採点すると、隣り合う回の期間が重なって値が似る。
    ふつうの標準誤差では区間が狭く出すぎるので、``lags`` 回先までの自己共分散を足す。
    """
    x = np.asarray([v for v in values if v is not None and not math.isnan(v)], dtype=float)
    n = len(x)
    if n < 2:
        return {"n": n, "mean": float(x.mean()) if n else None, "ci95": [None, None], "t": None}
    d = x - x.mean()
    var = float(d @ d) / n
    for lag in range(1, min(lags, n - 1) + 1):
        w = 1 - lag / (lags + 1)
        var += 2 * w * float(d[lag:] @ d[:-lag]) / n
    se = math.sqrt(max(var, 0.0) / n)
    mean = float(x.mean())
    return {
        "n": n,
        "mean": mean,
        "ci95": [mean - 1.96 * se, mean + 1.96 * se],
        "t": mean / se if se > 0 else None,
    }
