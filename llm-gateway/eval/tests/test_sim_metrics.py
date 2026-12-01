import numpy as np
import pandas as pd
import pytest

from llm_eval.sim.metrics import (
    Cohort,
    block_bootstrap_ci,
    ic_by_cohort,
    information_ratio,
    max_drawdown,
    random_pvalue,
)


def test_max_drawdown_and_information_ratio():
    nav = pd.Series([100.0, 110.0, 99.0, 120.0])
    assert max_drawdown(nav) == pytest.approx(99 / 110 - 1)
    assert information_ratio(pd.Series([0.001, 0.001])) is None  # ばらつきがない
    assert information_ratio(pd.Series([0.002, 0.0, 0.002, 0.0])) == pytest.approx(
        0.001 / np.std([0.002, 0, 0.002, 0], ddof=1) * np.sqrt(252)
    )


def test_block_bootstrap_ci_brackets_mean_and_widens_with_autocorrelation():
    rng = np.random.default_rng(1)
    iid = rng.normal(0.0004, 0.01, 500)
    lo, hi = block_bootstrap_ci(iid)
    assert lo < iid.mean() * 252 < hi
    # 20 日続けて同じ値 (重なりの強い系列) は、ふつうのブートストラップより広く出る
    sticky = np.repeat(rng.normal(0.0004, 0.01, 25), 20)
    wide = block_bootstrap_ci(sticky)
    narrow = block_bootstrap_ci(sticky, block=1)
    assert (wide[1] - wide[0]) > 2 * (narrow[1] - narrow[0])
    assert block_bootstrap_ci(iid[:30]) is None


def _cohorts(rng, n_cohorts, names, ic):
    out = []
    for _ in range(n_cohorts):
        signal = rng.normal(size=names)
        excess = ic * signal + np.sqrt(1 - ic**2) * rng.normal(size=names)
        stance = np.sign(signal) * (np.abs(signal) > 0.4)
        out.append(Cohort(weights=stance.astype(float), excess=excess * 0.08, slot=10_000))
    return out


def test_random_pvalue_is_roughly_uniform_without_skill():
    rng = np.random.default_rng(7)
    ps = [random_pvalue(_cohorts(rng, 12, 18, 0.0), long_only=False, n=200, seed=i)["p_value"] for i in range(120)]
    assert 0.4 < np.mean(ps) < 0.6
    assert np.mean(np.array(ps) < 0.05) < 0.12


def test_random_pvalue_and_ic_detect_skill():
    rng = np.random.default_rng(3)
    groups = _cohorts(rng, 26, 18, 0.3)
    result = random_pvalue(groups, long_only=False, n=500)
    assert result["p_value"] < 0.01 and result["actual_linear_pnl"] > result["random_p95"]
    assert result["random_mean"] == pytest.approx(0, abs=abs(result["actual_linear_pnl"]) / 3)
    assert np.mean(ic_by_cohort(groups)) > 0.15
    assert random_pvalue(groups, long_only=True, n=200)["p_value"] < 0.05


def test_ic_skips_cohorts_without_variation():
    same = Cohort(weights=np.ones(5), excess=np.arange(5.0), slot=1.0)
    tiny = Cohort(weights=np.array([1.0, -1.0]), excess=np.array([0.1, -0.1]), slot=1.0)
    assert ic_by_cohort([same, tiny]) == []
