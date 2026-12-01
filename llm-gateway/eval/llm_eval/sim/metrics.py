"""仮想売買の指標 (PROPOSAL-0019 §4.4)。外部に触れない純粋な関数だけを置く。

- 損益・年率・TOPIX 比・最大下落・インフォメーションレシオ・勝率・損益比・費用・ギャップ・税 (目安)
- IC: 判断のスコア (強気 +1・弱気 −1 × 確信度の重み) と TOPIX 比の超過リターンの順位相関の、組ごとの平均
- でたらめな判断との比較: 組の中で判断を銘柄の間で入れ替えて計算し直した損益の分布の中での順位 (p 値)
- 信頼区間: 4 週 (20 営業日) を 1 ブロックにしたブロック・ブートストラップ (組が重なるため)
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from llm_eval.sim.engine import STANCE_SIGN, Execution, Leg, Strategy

TRADING_DAYS = 252
BLOCK_DAYS = 20
BOOTSTRAP_N = 2000
TAX_RATE = 0.20315
MIN_IC_NAMES = 3
MIN_BOOTSTRAP_DAYS = 2 * BLOCK_DAYS


def max_drawdown(nav: pd.Series) -> float | None:
    if nav.empty:
        return None
    peak = nav.cummax()
    return float((nav / peak - 1).min())


def daily_excess(nav: pd.Series, bench_nav: pd.Series, capital: float) -> pd.Series:
    """日々の損益の差を元本で割ったもの (TOPIX 比の日次の損益率)。"""
    joined = pd.concat({"s": nav, "b": bench_nav}, axis=1).dropna()
    return (joined["s"].diff() - joined["b"].diff()).dropna() / capital


def information_ratio(excess: pd.Series) -> float | None:
    if len(excess) < 2 or float(excess.std(ddof=1)) == 0.0:
        return None
    return float(excess.mean() / excess.std(ddof=1) * np.sqrt(TRADING_DAYS))


def block_bootstrap_ci(
    values: Sequence[float],
    *,
    block: int = BLOCK_DAYS,
    n: int = BOOTSTRAP_N,
    scale: float = TRADING_DAYS,
    seed: int = 0,
) -> tuple[float, float] | None:
    """平均 × ``scale`` の 95% 信頼区間 (循環のブロック・ブートストラップ)。短すぎれば None。"""
    x = np.asarray(values, dtype=float)
    if len(x) < max(MIN_BOOTSTRAP_DAYS, 2 * block):
        return None
    rng = np.random.default_rng(seed)
    blocks = int(np.ceil(len(x) / block))
    starts = rng.integers(0, len(x), size=(n, blocks))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(n, -1)[:, : len(x)] % len(x)
    means = x[idx].mean(axis=1) * scale
    lo, hi = np.percentile(means, [2.5, 97.5])
    return float(lo), float(hi)


def signal_score(strategy: Strategy, stance: str, confidence: str | None) -> float:
    return STANCE_SIGN.get(stance, 0) * strategy.weight(confidence)


def _rank_corr(a: np.ndarray, b: np.ndarray) -> float | None:
    if len(a) < MIN_IC_NAMES or len(set(a)) < 2 or len(set(b)) < 2:
        return None
    ra, rb = pd.Series(a).rank().to_numpy(), pd.Series(b).rank().to_numpy()
    return float(np.corrcoef(ra, rb)[0, 1])


@dataclass(frozen=True)
class Cohort:
    """組ごとの判断の重み (符号つき) と、それに掛ける超過リターン。"""

    weights: np.ndarray  # 判断のスコア (強気 +w・弱気 −w・中立 0)
    excess: np.ndarray  # TOPIX 比 (long_only) または β でヘッジした後 (long_short) のリターン
    slot: float  # 1 銘柄の枠 (円)


def cohorts(
    executions: Sequence[Execution], strategy: Strategy, slots: dict[int, float], hedged: bool
) -> list[Cohort]:
    groups: dict = defaultdict(list)
    for e in executions:
        groups[e.cohort].append(e)
    out = []
    for _, items in sorted(groups.items(), key=lambda kv: kv[0]):
        w = np.array([signal_score(strategy, e.signal.stance, e.signal.confidence) for e in items])
        if hedged:
            x = np.array([e.ret - e.beta * e.ret_topix for e in items])
        else:
            x = np.array([e.ret - e.ret_topix for e in items])
        out.append(Cohort(weights=w, excess=x, slot=slots[items[0].signal.report_id]))
    return out


def ic_by_cohort(groups: Sequence[Cohort]) -> list[float]:
    return [ic for g in groups if (ic := _rank_corr(g.weights, g.excess)) is not None]


def _linear_pnl(groups: Sequence[Cohort], long_only: bool, perms: list[np.ndarray] | None = None) -> float:
    total = 0.0
    for i, g in enumerate(groups):
        w = g.weights if perms is None else g.weights[perms[i]]
        if long_only:
            w = np.clip(w, 0.0, None)
        total += g.slot * float(np.dot(w, g.excess))
    return total


def random_pvalue(
    groups: Sequence[Cohort], *, long_only: bool, n: int = 1000, seed: int = 0
) -> dict | None:
    """判断を組の中で銘柄の間に入れ替えて ``n`` 回計算し、実際の損益以上になった割合 (片側の p 値)。

    費用と株数の丸めを除いた線形の近似 (重み × 枠 × 超過リターン) で比べる。実際の損益も同じ近似で出す。
    """
    groups = [g for g in groups if len(g.weights) > 0]
    if not groups or n <= 0:
        return None
    rng = np.random.default_rng(seed)
    actual = _linear_pnl(groups, long_only)
    sims = np.array(
        [_linear_pnl(groups, long_only, [rng.permutation(len(g.weights)) for g in groups]) for _ in range(n)]
    )
    p = (1 + int(np.sum(sims >= actual - 1e-9))) / (n + 1)
    return {
        "p_value": float(p),
        "actual_linear_pnl": actual,
        "random_mean": float(sims.mean()),
        "random_p05": float(np.percentile(sims, 5)),
        "random_p95": float(np.percentile(sims, 95)),
        "n": n,
    }


def trade_stats(legs: Sequence[Leg]) -> dict:
    """分析ごと (銘柄・ヘッジ・残りの 1306.T を合わせた) の損益で、勝率と損益比を出す。"""
    by_report: dict[int, float] = defaultdict(float)
    for leg in legs:
        if leg.closed:
            by_report[leg.report_id] += leg.pnl
    pnls = np.array(list(by_report.values()))
    wins, losses = pnls[pnls > 0], pnls[pnls < 0]
    realized: dict[int, float] = defaultdict(float)
    for leg in legs:
        if leg.closed:
            realized[leg.exit_date.year] += leg.pnl
    gaps = [leg.gap for leg in legs if leg.gap is not None]
    return {
        "closed": len(pnls),
        "open": len({leg.report_id for leg in legs if not leg.closed}),
        "win_rate": float(len(wins) / len(pnls)) if len(pnls) else None,
        "payoff": float(wins.mean() / -losses.mean()) if len(wins) and len(losses) else None,
        "cost": float(sum(leg.cost for leg in legs)),
        "fee": float(sum(leg.fee for leg in legs)),
        "gap": float(sum(gaps)) if gaps else None,
        # 年間の確定損益に 20.315% (損失の繰越・NISA は扱わない目安)
        "tax_estimate": {str(y): round(max(0.0, v) * TAX_RATE, 0) for y, v in sorted(realized.items())},
    }
