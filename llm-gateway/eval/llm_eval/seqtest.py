"""毎週のぞいても誤りの確率が膨らまない区間 (C1) と、「負けていない」ことの確認 (C2)。PROPOSAL-0020 §4.5。

外部に触れない純粋な関数だけを置く。

- C1: 正規の混合による常に有効な信頼区間 (confidence sequence。Robbins の混合、Howard et al. 2021)。
  どの週で止めても、平均を含まない確率が ``alpha`` 以下になる。ふつうの区間より広いが、差が大きければ早く確定する。
  分散は Newey–West (``lags`` 回先までの自己共分散) で置き換える近似。21 営業日先のリターンを毎週並べると
  隣り合う週が重なるため
- C2: 新しいもの − 今のもの の区間の下限が ``−margin`` を上回れば「負けていない」とみなす
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

# 区間を最も狭くする週の目安 (約 3 か月)。これより前でも後でも有効だが、少し広くなる
TUNE_WEEKS = 12


def _clean(values: Sequence[float | None]) -> np.ndarray:
    return np.asarray([v for v in values if v is not None and not math.isnan(v)], dtype=float)


def long_run_variance(x: np.ndarray, lags: int) -> float:
    """Newey–West の長期分散 (1 件あたり)。"""
    n = len(x)
    d = x - x.mean()
    var = float(d @ d) / n
    for lag in range(1, min(lags, n - 1) + 1):
        w = 1 - lag / (lags + 1)
        var += 2 * w * float(d[lag:] @ d[:-lag]) / n
    return max(var, 0.0)


def confidence_sequence(
    values: Sequence[float | None], alpha: float = 0.05, lags: int = 4, tune: int = TUNE_WEEKS
) -> dict:
    """平均の常に有効な ``1 − alpha`` 区間。``decided`` は区間が 0 を含まなければ positive / negative。"""
    x = _clean(values)
    n = len(x)
    out: dict = {"n": n, "mean": float(x.mean()) if n else None, "cs": [None, None], "decided": None}
    if n < 2:
        return out
    var = long_run_variance(x, lags)
    if var <= 0:
        return out
    rho = var * tune
    v = n * var + rho
    radius = math.sqrt(v * math.log(v / (rho * alpha**2))) / n
    lo, hi = out["mean"] - radius, out["mean"] + radius
    out["cs"] = [lo, hi]
    out["decided"] = "positive" if lo > 0 else ("negative" if hi < 0 else None)
    return out


def noninferiority(result: dict, margin: float) -> str:
    """区間 (新しいもの − 今のもの) から判定する。better / not_worse / worse / undecided。"""
    lo, hi = result.get("cs") or [None, None]
    if lo is None or hi is None:
        return "undecided"
    if lo > 0:
        return "better"
    if lo > -margin:
        return "not_worse"
    if hi < -margin:
        return "worse"
    return "undecided"
