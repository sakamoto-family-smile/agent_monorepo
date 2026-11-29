"""採点の計算 (PROPOSAL-0018 §4.3)。外部に触れない純粋な関数だけを置く。

リターンはすべて単純リターン (終値の比 − 1)。日次の変動率は過去の日次リターンの標準偏差。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from itertools import pairwise

import numpy as np

BULLISH = "bullish"
NEUTRAL = "neutral"
BEARISH = "bearish"
STANCES = (BULLISH, NEUTRAL, BEARISH)

# 確信度 → 判断が当たる確率。3 区分なので当て推量は 1/3。結果がたまったら較正し直す
CONFIDENCE_PROB = {"high": 0.75, "medium": 0.6, "low": 0.45}


def classify(ret: float, band: float) -> str:
    """リターンを中立の幅 ±band で 3 区分にする (幅ちょうどは中立)。"""
    if ret > band:
        return BULLISH
    if ret < -band:
        return BEARISH
    return NEUTRAL


def neutral_band(k: float, daily_sigma: float, horizon_days: int) -> float:
    return k * daily_sigma * math.sqrt(horizon_days)


def stance_probs(stance: str, confidence: str | None) -> dict[str, float]:
    """判断と確信度を、3 区分の確率に置き換える。外れの 2 区分には残りを等分する。"""
    p = CONFIDENCE_PROB.get(confidence or "", CONFIDENCE_PROB["medium"])
    rest = (1.0 - p) / 2
    return {s: (p if s == stance else rest) for s in STANCES}


def brier(probs: Mapping[str, float], actual: str) -> float:
    """多区分のブライアースコア (0 が最良、2 が最悪)。"""
    return sum((probs.get(s, 0.0) - (1.0 if s == actual else 0.0)) ** 2 for s in STANCES)


def class_frequencies(rets: Sequence[float], band: float) -> dict[str, float]:
    """過去のリターンの 3 区分の割合。ブライアースキルのベースライン (過去の割合で答える予測) に使う。"""
    if not rets:
        return {s: 1 / 3 for s in STANCES}
    labels = [classify(r, band) for r in rets]
    return {s: labels.count(s) / len(labels) for s in STANCES}


def quantile_score(quantiles: Mapping[float, float], actual: float) -> float:
    """分位点の予測に対するピンボール損失の平均 × 2 (CRPS の近似)。値が小さいほどよい。

    予測帯は P10〜P90 の 5 点しかないので、CRPS そのものではなく同じ分位点で比べるための近似。
    モデルとランダムウォークを同じ分位点で計算して比べる。
    """
    losses = []
    for q, x in quantiles.items():
        indicator = 1.0 if actual < x else 0.0
        losses.append((indicator - q) * (x - actual))
    return 2 * float(np.mean(losses))


def random_walk_quantiles(
    levels: Sequence[float], daily_sigma: float, horizon_days: int
) -> dict[float, float]:
    """平均の動きを 0 とした対数正規のランダムウォークの分位点 (起点の価格を 1 とした比)。"""
    from statistics import NormalDist

    s = daily_sigma * math.sqrt(horizon_days)
    return {q: math.exp(s * NormalDist().inv_cdf(q)) for q in levels}


def pit(quantiles: Mapping[float, float], actual: float) -> float:
    """実績が予測分布のどの位置に来たか (0〜1)。分位点の間は直線で補い、外側は端の値で止める。

    P10 より下は 0.05、P90 より上は 0.95 として扱う (端の外は形が分からないため)。
    """
    pts = sorted(quantiles.items(), key=lambda kv: kv[1])
    lo_q, lo_x = pts[0]
    hi_q, hi_x = pts[-1]
    if actual < lo_x:
        return lo_q / 2
    if actual > hi_x:
        return (1 + hi_q) / 2
    for (q0, x0), (q1, x1) in pairwise(pts):
        if x0 <= actual <= x1:
            return q0 if x1 == x0 else q0 + (q1 - q0) * (actual - x0) / (x1 - x0)
    return hi_q


def in_band(bands: Mapping[float, float], lo: float, hi: float, actual: float) -> bool | None:
    if lo not in bands or hi not in bands:
        return None
    return bands[lo] <= actual <= bands[hi]


def beta(stock: Sequence[float], bench: Sequence[float]) -> float:
    """日次リターンの回帰の傾き。ベンチマークが動いていなければ 1 とみなす。"""
    x = np.asarray(bench, dtype=float)
    y = np.asarray(stock, dtype=float)
    var = float(np.var(x))
    if len(x) < 2 or var == 0.0:
        return 1.0
    return float(np.cov(x, y, bias=True)[0, 1] / var)


def decompose(ret: float, ret_bench: float, b: float, ret_sector: float | None) -> dict[str, float]:
    """実績のリターンを「β × ベンチマーク + 業種の超過分 + 個別部分」に分ける。和は ret に一致する。"""
    market = b * ret_bench
    sector = 0.0 if ret_sector is None else ret_sector - ret_bench
    return {"market": market, "sector": sector, "idio": ret - market - sector}


def wilson_interval(hits: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """的中率の Wilson の信頼区間。n=0 なら (0, 1)。"""
    if n == 0:
        return (0.0, 1.0)
    p = hits / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, center - half), min(1.0, center + half))
