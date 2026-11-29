"""ドリフト検査の統計 (PROPOSAL-0018 §4.4)。外部に触れない純粋な関数だけを置く。

scipy を入れないため、カイ二乗分布の上側確率は整数の自由度に限った閉じた式で計算する。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

# 検査に必要な最小件数。これより少なければ判定しない (ノイズを劣化と見誤らない)
MIN_RECENT = 20
MIN_REFERENCE = 40
# 1 週の件数は数十件しかないので、区切りは 5 つにする (10 だと同じ分布でも PSI が 0.25 を超えやすい)
PSI_BINS = 5
PSI_EPS = 1e-4
PSI_ALERT = 0.25
# PSI がしきい値を超えても、入れ替え検定で偶然と区別できなければ知らせない
PSI_PERMUTATIONS = 500
PSI_ALERT_P = 0.01
CHI2_ALERT_P = 0.01


@dataclass(frozen=True)
class TestResult:
    value: float | None  # 統計量 (カイ二乗の p 値、または PSI)
    n_recent: int
    n_reference: int
    alert: bool
    insufficient: bool = False
    p_value: float | None = None  # PSI の入れ替え検定の p 値


def chi2_sf(x: float, df: int) -> float:
    """自由度 df (正の整数) のカイ二乗分布で、x 以上になる確率。"""
    if df < 1:
        raise ValueError("df must be >= 1")
    if x <= 0:
        return 1.0
    half = x / 2
    if df % 2 == 0:
        # P = e^{-x/2} Σ_{i<df/2} (x/2)^i / i!
        term, total = 1.0, 1.0
        for i in range(1, df // 2):
            term *= half / i
            total += term
        return min(1.0, math.exp(-half) * total)
    # 奇数: P = erfc(√(x/2)) + e^{-x/2} Σ_{i=1}^{(df-1)/2} (x/2)^{i-1/2} / Γ(i+1/2)
    total = math.erfc(math.sqrt(half))
    term = math.sqrt(half) / math.gamma(1.5)
    for i in range(1, (df - 1) // 2 + 1):
        if i > 1:
            term *= half / (i - 0.5)
        total += math.exp(-half) * term
    return min(1.0, total)


def chi_square_homogeneity(
    recent: Mapping[str, int], reference: Mapping[str, int], categories: Sequence[str]
) -> TestResult:
    """2 つの期間の区分の割合が同じかを、2×K の分割表のカイ二乗検定で調べる。value は p 値。"""
    n_r = sum(recent.get(c, 0) for c in categories)
    n_f = sum(reference.get(c, 0) for c in categories)
    if n_r < MIN_RECENT or n_f < MIN_REFERENCE:
        return TestResult(None, n_r, n_f, alert=False, insufficient=True)
    cols = [c for c in categories if recent.get(c, 0) + reference.get(c, 0) > 0]
    if len(cols) < 2:
        return TestResult(1.0, n_r, n_f, alert=False)
    total = n_r + n_f
    stat = 0.0
    for c in cols:
        col = recent.get(c, 0) + reference.get(c, 0)
        for observed, row in ((recent.get(c, 0), n_r), (reference.get(c, 0), n_f)):
            expected = row * col / total
            stat += (observed - expected) ** 2 / expected
    p = chi2_sf(stat, len(cols) - 1)
    return TestResult(p, n_r, n_f, alert=p < CHI2_ALERT_P)


def _psi_value(ref: np.ndarray, cur: np.ndarray, edges: np.ndarray) -> float:
    k = len(edges) + 1
    ref_share = np.bincount(np.searchsorted(edges, ref, side="right"), minlength=k) / len(ref)
    cur_share = np.bincount(np.searchsorted(edges, cur, side="right"), minlength=k) / len(cur)
    ref_share = np.clip(ref_share, PSI_EPS, None)
    cur_share = np.clip(cur_share, PSI_EPS, None)
    return float(np.sum((cur_share - ref_share) * np.log(cur_share / ref_share)))


def psi(reference: Sequence[float], recent: Sequence[float], bins: int = PSI_BINS) -> TestResult:
    """Population Stability Index。区切りは基準期間の分位点。value は PSI。

    件数が少ないと同じ分布でも PSI は大きく出るので、2 つの期間を混ぜて分け直す入れ替え検定で
    p 値も出し、PSI > 0.25 かつ p < 0.01 のときだけ異常とする。
    """
    ref = np.asarray([v for v in reference if v is not None], dtype=float)
    cur = np.asarray([v for v in recent if v is not None], dtype=float)
    if len(cur) < MIN_RECENT or len(ref) < MIN_REFERENCE:
        return TestResult(None, len(cur), len(ref), alert=False, insufficient=True)

    def edges_of(values: np.ndarray) -> np.ndarray:
        return np.unique(np.quantile(values, np.linspace(0, 1, bins + 1)[1:-1]))

    value = _psi_value(ref, cur, edges_of(ref))
    p_value = None
    if value > PSI_ALERT:
        rng = np.random.default_rng(0)  # 同じデータなら同じ判定にする
        pooled = np.concatenate([ref, cur])
        hits = 0
        for _ in range(PSI_PERMUTATIONS):
            perm = rng.permutation(pooled)
            r, c = perm[: len(ref)], perm[len(ref):]
            hits += _psi_value(r, c, edges_of(r)) >= value
        p_value = (hits + 1) / (PSI_PERMUTATIONS + 1)
    alert = p_value is not None and p_value < PSI_ALERT_P
    return TestResult(value, len(cur), len(ref), alert=alert, p_value=p_value)


def counts(values: Sequence[str | None]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        if v is not None:
            out[v] = out.get(v, 0) + 1
    return out


def shares(c: Mapping[str, int], categories: Sequence[str]) -> dict[str, float]:
    n = sum(c.get(k, 0) for k in categories)
    return {k: (c.get(k, 0) / n if n else 0.0) for k in categories}
