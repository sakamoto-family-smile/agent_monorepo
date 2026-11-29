from datetime import date

import numpy as np
import pandas as pd
from conftest import business_days

from llm_eval import disturbance
from llm_eval.prices import Actions


def test_in_tails_boundaries():
    hist = np.linspace(-0.1, 0.1, 101)
    lo, hi = np.quantile(hist, [0.1, 0.9])
    assert disturbance.in_tails(lo, hist) and disturbance.in_tails(hi, hist)
    assert not disturbance.in_tails(0.0, hist)
    assert not disturbance.in_tails(1.0, hist[:10])  # 履歴が短いときはタグを付けない


def test_rolling_returns():
    s = pd.Series([100.0, 110.0, 121.0])
    assert np.allclose(disturbance.rolling_returns(s, 1), [0.1, 0.1])
    assert len(disturbance.rolling_returns(s, 5)) == 0


def _tag(**kw):
    days = business_days(date(2023, 1, 2), date(2026, 6, 30))
    rng = np.random.default_rng(3)
    bench = pd.Series(2500 * np.cumprod(1 + rng.normal(0, 0.01, len(days))), index=days)
    base, end = date(2026, 6, 1), date(2026, 6, 30)
    params = {
        "base_date": base, "end_date": end, "horizon": 21, "base_close": 1000.0, "ret_bench": 0.0,
        "bench_hist": bench[bench.index <= base], "bench_window": bench[bench.index >= base],
        "sector_excess": None, "sector_excess_hist": None, "earnings_dates": None, "fx_change": None,
        "actions": Actions(),
    }
    params.update(kw)
    return disturbance.tag(**params)


def test_market_shock_from_large_topix_move():
    assert _tag(ret_bench=0.25).market is True
    assert _tag(ret_bench=0.0).detail["market_tail"] is False


def test_unknown_inputs_stay_none():
    d = _tag()
    assert d.earnings is None and d.sector is None and d.fx is None


def test_fx_and_corporate_actions():
    assert _tag(fx_change=0.051).fx is True
    assert _tag(fx_change=-0.049).fx is False
    assert _tag(actions=Actions(splits=(date(2026, 6, 10),))).corporate_action is True
    assert _tag(actions=Actions(dividends=((date(2026, 6, 10), 40.0),))).corporate_action is True
    assert _tag(actions=Actions(dividends=((date(2026, 6, 10), 20.0),))).corporate_action is False


def test_macro_tag_from_calendar():
    d = _tag(base_date=date(2026, 6, 1), end_date=date(2026, 6, 30))
    assert d.macro is True
    assert d.detail["macro_events"] == ["BOJ 2026-06-16", "FOMC 2026-06-17"]


def test_primary_cause_follows_largest_part():
    d = _tag(earnings_dates=[date(2026, 6, 5)])
    assert disturbance.primary_cause(d, {"market": 0.1, "sector": 0.01, "idio": 0.02}) == "market"
    assert disturbance.primary_cause(d, {"market": 0.0, "sector": -0.05, "idio": 0.02}) == "sector"
    assert disturbance.primary_cause(d, {"market": 0.0, "sector": 0.0, "idio": -0.2}) == "earnings"
    plain = _tag(earnings_dates=[])
    assert disturbance.primary_cause(plain, {"market": 0.0, "sector": 0.0, "idio": 0.2}) == "unknown"
