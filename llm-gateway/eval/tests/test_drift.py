import math

import numpy as np
import pytest

from llm_eval import drift


@pytest.mark.parametrize(
    ("x", "df", "expected"),
    [
        # scipy.stats.chi2.sf の値
        (3.841458820694124, 1, 0.05),
        (5.991464547107979, 2, 0.05),
        (9.21034037197618, 2, 0.01),
        (7.814727903251178, 3, 0.05),
        (11.070497693516351, 5, 0.05),
        (2.0, 4, 0.7357588823428847),
    ],
)
def test_chi2_sf_matches_reference(x, df, expected):
    assert math.isclose(drift.chi2_sf(x, df), expected, rel_tol=1e-9)


def test_chi2_sf_edges():
    assert drift.chi2_sf(0, 2) == 1.0
    with pytest.raises(ValueError):
        drift.chi2_sf(1.0, 0)


def test_chi_square_detects_shift_and_ignores_same_mix():
    cats = ("bullish", "neutral", "bearish")
    ref = {"bullish": 40, "neutral": 40, "bearish": 40}
    same = drift.chi_square_homogeneity({"bullish": 10, "neutral": 10, "bearish": 10}, ref, cats)
    assert not same.alert and same.value > 0.9
    shifted = drift.chi_square_homogeneity({"bullish": 2, "neutral": 6, "bearish": 22}, ref, cats)
    assert shifted.alert and shifted.value < 0.01


def test_chi_square_needs_enough_reports():
    res = drift.chi_square_homogeneity({"bullish": 5}, {"bullish": 50, "bearish": 50}, ("bullish", "bearish"))
    assert res.insufficient and res.value is None and not res.alert


def test_psi_detects_shifted_distribution_only():
    rng = np.random.default_rng(0)
    ref = rng.normal(10_000, 1_000, 400)
    same = drift.psi(ref, rng.normal(10_000, 1_000, 60))
    assert not same.alert
    shifted = drift.psi(ref, rng.normal(13_000, 1_000, 60))
    assert shifted.alert and shifted.value > 0.25 and shifted.p_value < 0.01


def test_psi_does_not_alert_on_small_sample_noise():
    # 件数が少ないと同じ分布でも PSI は 0.25 を超えることがある。入れ替え検定で誤報を抑える
    rng = np.random.default_rng(1)
    alerts = sum(drift.psi(rng.lognormal(9, 0.4, 300), rng.lognormal(9, 0.4, 20)).alert for _ in range(100))
    assert alerts <= 5


def test_psi_skips_missing_values_and_small_samples():
    res = drift.psi([1.0] * 50, [None] * 30)
    assert res.insufficient and not res.alert
