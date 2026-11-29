from datetime import date

import numpy as np
import pytest
from conftest import FakeData, business_days, random_walk

from llm_eval import calibrate
from llm_eval.prices import TOPIX


def test_k_splits_normal_excess_returns_into_thirds():
    days = business_days(date(2021, 1, 4), date(2026, 11, 27))
    rng = np.random.default_rng(5)
    b = rng.normal(0, 0.01, len(days))
    series = {TOPIX: random_walk(days, 2500, b)}
    tickers = []
    for i in range(10):
        t = f"{1000 + i}.T"
        series[t] = random_walk(days, 1000, b + rng.normal(0, 0.015, len(days)))
        tickers.append(t)
    result = calibrate.calibrate_k(FakeData(series=series), tickers, years=5, today=date(2026, 11, 27))
    # 標準化した超過リターンが正規分布なら P(|z| < k) = 1/3 となる k ≈ 0.43
    assert result["k"] == pytest.approx(0.43, abs=0.06)
    assert result["shares"]["neutral"] == pytest.approx(1 / 3, abs=0.02)
    assert result["n"] > 400
