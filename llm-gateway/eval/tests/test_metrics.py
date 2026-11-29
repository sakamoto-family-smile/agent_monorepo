import math

import numpy as np
import pytest

from llm_eval import metrics


def test_classify_uses_band_inclusive_for_neutral():
    assert metrics.classify(0.031, 0.03) == "bullish"
    assert metrics.classify(0.03, 0.03) == "neutral"
    assert metrics.classify(-0.03, 0.03) == "neutral"
    assert metrics.classify(-0.031, 0.03) == "bearish"


def test_neutral_band_scales_with_sqrt_horizon():
    assert metrics.neutral_band(0.5, 0.01, 21) == pytest.approx(0.5 * 0.01 * math.sqrt(21))


def test_brier_perfect_and_worst():
    assert metrics.brier({"bullish": 1.0}, "bullish") == 0.0
    assert metrics.brier({"bullish": 1.0}, "bearish") == 2.0
    probs = metrics.stance_probs("bullish", "medium")
    assert probs == pytest.approx({"bullish": 0.6, "neutral": 0.2, "bearish": 0.2})
    # (0.6-1)^2 + 0.2^2 + 0.2^2
    assert metrics.brier(probs, "bullish") == pytest.approx(0.24)


def test_unknown_confidence_falls_back_to_medium():
    assert metrics.stance_probs("bearish", None)["bearish"] == 0.6


def test_class_frequencies():
    freq = metrics.class_frequencies([0.05, 0.0, -0.05, 0.06], 0.01)
    assert freq == {"bullish": 0.5, "neutral": 0.25, "bearish": 0.25}
    assert metrics.class_frequencies([], 0.01)["neutral"] == pytest.approx(1 / 3)


def test_quantile_score_zero_when_all_quantiles_hit_actual():
    assert metrics.quantile_score({0.1: 1.0, 0.5: 1.0, 0.9: 1.0}, 1.0) == 0.0


def test_quantile_score_known_value():
    # q=0.5, x=1.1, y=1.0: (1-0.5)*(0.1)=0.05 → ×2 = 0.1
    assert metrics.quantile_score({0.5: 1.1}, 1.0) == pytest.approx(0.1)


def test_quantile_score_prefers_sharper_correct_forecast():
    wide = {0.1: 0.8, 0.5: 1.0, 0.9: 1.2}
    sharp = {0.1: 0.95, 0.5: 1.0, 0.9: 1.05}
    assert metrics.quantile_score(sharp, 1.01) < metrics.quantile_score(wide, 1.01)


def test_random_walk_quantiles_median_is_one():
    q = metrics.random_walk_quantiles([0.1, 0.5, 0.9], 0.02, 21)
    assert q[0.5] == pytest.approx(1.0)
    assert q[0.1] < 1.0 < q[0.9]


def test_pit_interpolates_and_clamps_tails():
    bands = {0.1: 0.9, 0.25: 0.95, 0.5: 1.0, 0.75: 1.05, 0.9: 1.1}
    assert metrics.pit(bands, 1.0) == pytest.approx(0.5)
    assert metrics.pit(bands, 1.025) == pytest.approx(0.625)
    assert metrics.pit(bands, 0.5) == pytest.approx(0.05)
    assert metrics.pit(bands, 2.0) == pytest.approx(0.95)


def test_in_band_edges_and_missing():
    bands = {0.1: 0.9, 0.9: 1.1}
    assert metrics.in_band(bands, 0.1, 0.9, 0.9) is True
    assert metrics.in_band(bands, 0.1, 0.9, 1.11) is False
    assert metrics.in_band(bands, 0.25, 0.75, 1.0) is None


def test_beta_recovers_known_slope():
    rng = np.random.default_rng(0)
    bench = rng.normal(0, 0.01, 500)
    stock = 1.5 * bench + rng.normal(0, 0.002, 500)
    assert metrics.beta(stock, bench) == pytest.approx(1.5, abs=0.05)
    assert metrics.beta([0.01, 0.02], [0.0, 0.0]) == 1.0


def test_decompose_parts_sum_to_return():
    parts = metrics.decompose(0.10, 0.04, 1.2, 0.06)
    assert parts["market"] == pytest.approx(0.048)
    assert parts["sector"] == pytest.approx(0.02)
    assert sum(parts.values()) == pytest.approx(0.10)
    assert metrics.decompose(0.1, 0.04, 1.0, None)["sector"] == 0.0


def test_wilson_interval_known_values():
    lo, hi = metrics.wilson_interval(8, 10)
    assert (round(lo, 3), round(hi, 3)) == (0.490, 0.943)
    assert metrics.wilson_interval(0, 0) == (0.0, 1.0)
    # 45 件・的中 36 (80%) で幅はおよそ ±12%
    lo, hi = metrics.wilson_interval(36, 45)
    assert 0.2 < hi - lo < 0.25
