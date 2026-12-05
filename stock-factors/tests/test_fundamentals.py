from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from stock_factors import (
    FACTOR_NAMES,
    FACTOR_NAMES_V2,
    FUNDAMENTAL_FACTORS,
    SIZE,
    compute_fundamental_factors,
    latest_filings,
    score_factors,
    split_factor_since,
    ttm_net_profit,
)


def _filing(ticker: str, doc: str, submit: str, end: str, kind: str = "FY", **values: float) -> dict:
    base = {"ticker": ticker, "doc_id": doc, "submit_date": submit, "period_end": end, "period_kind": kind}
    return {**base, **values}


def test_latest_filings_uses_only_documents_submitted_before_the_day() -> None:
    filings = pd.DataFrame(
        [
            _filing("A.T", "d1", "2024-06-20", "2024-03-31", net_profit=10),
            _filing("A.T", "d2", "2024-11-12", "2024-09-30", "HY", net_profit=7),
            _filing("B.T", "d3", "2024-06-25", "2024-03-31", net_profit=5),
        ]
    )
    # 提出日の当日は使わない (引け後に出た書類を、その日の終値に使わないため)
    got = latest_filings(filings, "2024-11-12")
    assert got.loc["A.T", "doc_id"] == "d1"
    got = latest_filings(filings, "2024-11-13")
    assert got.loc["A.T", "doc_id"] == "d2"
    assert got.loc["B.T", "doc_id"] == "d3"
    assert "C.T" not in got.index
    # 提出前の日には何もない
    assert latest_filings(filings, "2024-06-20").empty


def test_latest_filings_drops_stale_documents() -> None:
    filings = pd.DataFrame([_filing("A.T", "d1", "2022-06-20", "2022-03-31", net_profit=1)])
    assert latest_filings(filings, "2023-06-01").index.tolist() == ["A.T"]
    assert latest_filings(filings, "2024-01-01").empty


def test_ttm_net_profit_rolls_interim_documents() -> None:
    latest = pd.DataFrame(
        {
            "period_kind": ["FY", "HY", "Q2", "HY"],
            "net_profit": [100.0, 60.0, 30.0, 60.0],
            "prior_net_profit": [np.nan, 50.0, 20.0, np.nan],
            "prior_year_net_profit": [np.nan, 90.0, 70.0, 90.0],
        },
        index=["A", "B", "C", "D"],
    )
    got = ttm_net_profit(latest)
    assert got["A"] == 100
    assert got["B"] == 90 + 60 - 50
    assert got["C"] == 70 + 30 - 20
    assert math.isnan(got["D"])


def test_split_factor_since_multiplies_splits_after_the_date() -> None:
    idx = pd.to_datetime(["2024-01-04", "2024-04-01", "2024-10-01"])
    splits = pd.DataFrame({"A.T": [0.0, 2.0, 5.0], "B.T": [0.0, 0.0, 0.0]}, index=idx)
    since = pd.Series({"A.T": pd.Timestamp("2024-03-01"), "B.T": pd.Timestamp("2024-03-01"), "C.T": pd.Timestamp("2024-01-01")})
    got = split_factor_since(splits, since)
    assert got["A.T"] == 10.0
    assert got["B.T"] == 1.0
    assert got["C.T"] == 1.0
    # 効力日が提出日と同じ日の分割は、提出日の株数にもう入っているので掛けない
    assert split_factor_since(splits, pd.Series({"A.T": pd.Timestamp("2024-04-01")}))["A.T"] == 5.0


def test_compute_fundamental_factors_hand_calculated() -> None:
    latest = pd.DataFrame(
        {
            "period_kind": ["FY"],
            "net_sales": [1000.0],
            "prior_net_sales": [800.0],
            "operating_profit": [100.0],
            "prior_operating_profit": [80.0],
            "net_profit": [60.0],
            "equity": [500.0],
            "shares_issued": [110.0],
            "treasury_shares": [10.0],
        },
        index=["A.T"],
    )
    price = pd.Series({"A.T": 6.0})
    got = compute_fundamental_factors(latest, price, pd.Series({"A.T": 2.0}))
    mcap = (110 - 10) * 2 * 6.0
    assert got.loc["A.T", "earnings_yield"] == pytest.approx(60 / mcap)
    assert got.loc["A.T", "book_yield"] == pytest.approx(500 / mcap)
    assert got.loc["A.T", "roe"] == pytest.approx(60 / 500)
    assert got.loc["A.T", "margin_change"] == pytest.approx(0.1 - 0.1)
    assert got.loc["A.T", "profit_growth"] == pytest.approx(20 / 80)
    assert got.loc["A.T", SIZE] == pytest.approx(math.log(mcap))
    assert list(got.columns) == [*FUNDAMENTAL_FACTORS, SIZE]


def test_compute_fundamental_factors_missing_and_edge_values() -> None:
    latest = pd.DataFrame(
        {
            "period_kind": ["FY", "FY"],
            # 銀行: 営業利益がなく経常利益で代える
            "ordinary_profit": [50.0, np.nan],
            "prior_ordinary_profit": [-25.0, np.nan],
            "net_profit": [30.0, -10.0],
            "equity": [300.0, -5.0],
            "shares_issued": [10.0, 10.0],
        },
        index=["BANK.T", "NEG.T"],
    )
    price = pd.Series({"BANK.T": 10.0, "NEG.T": 10.0, "NONE.T": 10.0})
    got = compute_fundamental_factors(latest, price)
    # 前年が赤字でも伸び率は 絶対値で割る
    assert got.loc["BANK.T", "profit_growth"] == pytest.approx((50 + 25) / 25)
    # 売上がないので利益率の変化は出ない
    assert math.isnan(got.loc["BANK.T", "margin_change"])
    # 自己資本が負なら ROE は出さない
    assert math.isnan(got.loc["NEG.T", "roe"])
    assert got.loc["NEG.T", "earnings_yield"] < 0
    # 書類のない銘柄はすべて NaN
    assert got.loc["NONE.T"].isna().all()


def test_v2_factor_names_extend_v1_and_score_with_equal_weights() -> None:
    assert FACTOR_NAMES_V2[: len(FACTOR_NAMES)] == FACTOR_NAMES
    factors = pd.DataFrame(
        np.arange(30, dtype=float).reshape(3, 10),
        index=["A", "B", "C"],
        columns=list(FACTOR_NAMES_V2),
    )
    scored = score_factors(factors, pd.Series({"A": "x", "B": "x", "C": "x"}))
    assert scored["rank"].to_dict() == {"C": 1, "B": 2, "A": 3}


def _v2_frame() -> tuple[pd.DataFrame, pd.Series]:
    # 6 銘柄、同じ業種。FULL1〜FULL5 はすべての因子があり、NOFUND は決算の因子がない
    rng = np.random.default_rng(0)
    index = ["FULL1", "FULL2", "FULL3", "FULL4", "FULL5", "NOFUND"]
    factors = pd.DataFrame(rng.normal(size=(6, 10)), index=index, columns=list(FACTOR_NAMES_V2))
    # NOFUND は値動きの因子がどれも 1 位
    factors.loc["NOFUND", list(FACTOR_NAMES)] = 10.0
    factors.loc["NOFUND", list(FUNDAMENTAL_FACTORS)] = np.nan
    return factors, pd.Series({t: "x" for t in index})


def test_v2_missing_fundamentals_are_filled_with_neutral_rank() -> None:
    factors, sectors = _v2_frame()
    scored = score_factors(factors, sectors, neutral=FUNDAMENTAL_FACTORS)
    # 値動きの 5 因子が 1.0、決算の 5 因子が中立の 0.5 で、平均は 0.75
    assert scored.loc["NOFUND", "score"] == pytest.approx(0.75)
    assert scored.loc["NOFUND", list(FUNDAMENTAL_FACTORS)].eq(0.5).all()
    assert scored.loc["NOFUND", "n_factors"] == len(FACTOR_NAMES)
    assert scored.loc["FULL1", "n_factors"] == len(FACTOR_NAMES_V2)


def test_v2_fill_does_not_change_scores_of_stocks_with_full_data() -> None:
    factors, sectors = _v2_frame()
    filled = score_factors(factors, sectors, neutral=FUNDAMENTAL_FACTORS)
    plain = score_factors(factors, sectors)
    full = ["FULL1", "FULL2", "FULL3", "FULL4", "FULL5"]
    pd.testing.assert_series_equal(filled.loc[full, "score"], plain.loc[full, "score"])
    # 埋めないと値動きだけの平均 1.0 になって 1 位に浮く
    assert plain.loc["NOFUND", "rank"] == 1


def test_neutral_fill_does_not_rescue_stocks_without_enough_price_factors() -> None:
    factors, sectors = _v2_frame()
    factors.loc["NOFUND", list(FACTOR_NAMES)[:3]] = np.nan
    scored = score_factors(factors, sectors, neutral=FUNDAMENTAL_FACTORS)
    assert math.isnan(scored.loc["NOFUND", "score"])
    assert scored.loc["NOFUND", "n_factors"] == 2
