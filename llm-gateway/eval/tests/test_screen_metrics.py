import numpy as np
import pandas as pd
import pytest

from llm_eval.screen_metrics import cross_section, hac_mean, rank_ic


def test_rank_ic_is_spearman():
    s = pd.Series(np.arange(50, dtype=float))
    assert rank_ic(s, s**3) == pytest.approx(1.0)
    assert rank_ic(s, -s) == pytest.approx(-1.0)
    assert rank_ic(s.iloc[:10], s.iloc[:10]) is None  # 銘柄が少なすぎる


def test_cross_section_deciles_and_selected():
    idx = [f"T{i}" for i in range(100)]
    score = pd.Series(np.arange(100, dtype=float), index=idx)
    excess = pd.Series(np.arange(100, dtype=float) / 100, index=idx)
    selected = pd.Series([i >= 90 for i in range(100)], index=idx)
    out = cross_section(score, excess, selected)
    assert out["n"] == 100 and out["ic"] == pytest.approx(1.0)
    assert out["top_bottom"] == pytest.approx(0.945 - 0.045)
    assert out["selected_excess"] == pytest.approx(0.945 - 0.495)
    assert out["universe_excess"] == pytest.approx(0.495)


def test_hac_widens_interval_for_overlapping_series():
    rng = np.random.default_rng(0)
    noise = rng.normal(0, 1, 400)
    overlapped = np.convolve(noise, np.ones(5) / 5, mode="valid")  # 5 回分重なった平均
    plain = hac_mean(overlapped, 0)
    hac = hac_mean(overlapped, 4)
    width = lambda r: r["ci95"][1] - r["ci95"][0]
    assert width(hac) > 1.5 * width(plain)
    assert hac_mean([None, 1.0], 1)["n"] == 1
