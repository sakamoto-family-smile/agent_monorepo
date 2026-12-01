import numpy as np
import pandas as pd
import pytest

from stock_factors import FACTOR_NAMES, MIN_HISTORY, compute_factors, score_factors, select_top


def _frames(n_days: int = 300, tickers=("A", "B", "C")) -> tuple[pd.DataFrame, pd.DataFrame]:
    idx = pd.bdate_range("2024-01-01", periods=n_days)
    close = pd.DataFrame({t: np.full(n_days, 100.0) for t in tickers}, index=idx)
    volume = pd.DataFrame({t: np.full(n_days, 1000.0) for t in tickers}, index=idx)
    return close, volume


def test_factors_match_hand_calculation():
    close, volume = _frames()
    n = len(close)
    a = close["A"].to_numpy().copy()
    a[n - 1 - 252] = 50.0  # 1 年前
    a[n - 1 - 21] = 80.0  # 1 か月前
    a[n - 1] = 88.0  # 基準日
    a[n - 100] = 120.0  # 52 週の高値
    close["A"] = a
    volume.iloc[-20:, 0] = 3000.0
    f = compute_factors(close, volume)
    assert f.loc["A", "momentum_12_1"] == pytest.approx(80 / 50 - 1)
    assert f.loc["A", "reversal_1m"] == pytest.approx(-(88 / 80 - 1))
    assert f.loc["A", "high_52w"] == pytest.approx(88 / 120 - 1)
    # 出来高: 直近 20 日 3000、120 日の平均 (20×3000 + 100×1000)/120
    assert f.loc["A", "volume_trend"] == pytest.approx(
        np.log(3000 / ((20 * 3000 + 100 * 1000) / 120))
    )
    assert f.loc["B", "low_vol_60d"] == pytest.approx(0.0)
    assert list(f.columns) == list(FACTOR_NAMES)


def test_low_vol_is_negative_std_of_log_returns():
    close, volume = _frames()
    rng = np.random.default_rng(0)
    r = rng.normal(0, 0.02, len(close))
    close["A"] = 100 * np.exp(np.cumsum(r))
    f = compute_factors(close, volume)
    assert f.loc["A", "low_vol_60d"] == pytest.approx(-np.std(r[-60:], ddof=1))


def test_short_history_gives_nan():
    close, volume = _frames(n_days=MIN_HISTORY - 1)
    assert compute_factors(close, volume).isna().all().all()


def test_too_many_missing_closes_gives_nan():
    close, volume = _frames()
    close.iloc[-100:-60, 0] = np.nan  # 40 日欠け
    f = compute_factors(close, volume)
    assert f.loc["A"].isna().all()
    assert f.loc["B"].notna().all()


def test_score_ranks_within_sector():
    tickers = [f"T{i}" for i in range(10)]
    factors = pd.DataFrame(
        {name: np.arange(10, dtype=float) for name in FACTOR_NAMES}, index=tickers
    )
    # 業種 X は T0〜T4、Y は T5〜T9。どちらの業種でも最後の銘柄が業種の中で最上位
    sectors = pd.Series(["X"] * 5 + ["Y"] * 5, index=tickers)
    s = score_factors(factors, sectors)
    assert s.loc["T4", "score"] == pytest.approx(1.0)
    assert s.loc["T9", "score"] == pytest.approx(1.0)
    assert s.loc["T0", "score"] == pytest.approx(0.2)
    assert set(s["rank"]) == set(range(1, 11))


def test_small_sectors_are_pooled_and_missing_factors_drop_score():
    tickers = ["A", "B", "C"]
    factors = pd.DataFrame({name: [1.0, 2.0, 3.0] for name in FACTOR_NAMES}, index=tickers)
    factors.loc["C", ["momentum_12_1", "reversal_1m", "high_52w"]] = np.nan
    sectors = pd.Series(["X", "Y", "Z"], index=tickers)  # どれも 5 銘柄未満 → まとめて順位
    s = score_factors(factors, sectors)
    assert s.loc["B", "score"] > s.loc["A", "score"]
    assert np.isnan(s.loc["C", "score"])  # 因子が 2 つしかない


def test_select_top_caps_each_sector():
    score = pd.Series([0.9, 0.8, 0.7, 0.6, 0.5], index=list("ABCDE"))
    sectors = pd.Series(["X", "X", "X", "Y", "Y"], index=list("ABCDE"))
    assert select_top(score, sectors, n=4, per_sector=2) == ["A", "B", "D", "E"]
    assert select_top(score, sectors, n=2, per_sector=2) == ["A", "B"]


def test_clean_closes_masks_split_glitches():
    from stock_factors import clean_closes

    close, _ = _frames(n_days=30, tickers=("A",))
    close.iloc[10, 0] = 10.0  # 1/10 の値が 1 日だけ混ざる
    cleaned = clean_closes(close)
    assert np.isnan(cleaned.iloc[10, 0])
    assert cleaned.drop(close.index[10]).notna().all().all()
