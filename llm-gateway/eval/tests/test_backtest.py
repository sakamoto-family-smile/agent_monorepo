from datetime import date

import numpy as np
import pandas as pd
import pytest

from llm_eval import backtest

N = 60


def _market(days: int = 420, seed: int = 0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """12-1 か月のモメンタムが翌月も続く (勢いのある銘柄ほど上がり続ける) 合成データ。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-01", periods=days)
    drift = np.linspace(-0.002, 0.002, N)  # 銘柄ごとに一定の傾き
    rets = drift + rng.normal(0, 0.005, (days, N))
    close = pd.DataFrame(100 * np.exp(np.cumsum(rets, axis=0)), index=idx, columns=[f"{1000 + i}.T" for i in range(N)])
    close["1306.T"] = 2000.0
    volume = pd.DataFrame(1e5, index=idx, columns=close.columns)
    return close, volume


def test_backtest_finds_persistent_momentum():
    close, volume = _market()
    sectors = pd.Series({c: "情報・通信業" for c in close.columns})
    rows = backtest.backtest(close, volume, sectors, universe=N, top_n=10)
    assert rows and all(r["universe_size"] == N for r in rows)
    summary = backtest.summarize(rows)
    assert summary["ic"]["mean"] > 0.3
    assert summary["factor_ic"]["momentum_12_1"] > 0.5
    assert summary["selected_vs_topix"]["mean"] > 0
    assert summary["survivorship_bias"] is True


def test_month_end_positions():
    idx = pd.DatetimeIndex(["2026-01-29", "2026-01-30", "2026-02-02", "2026-02-27", "2026-03-02"])
    assert backtest.month_end_positions(idx, 0, 4) == [1, 3]


def test_load_bars_saves_and_does_not_refetch(engine):
    calls = []
    close, volume = _market(days=30)

    def fetch(tickers, start, end, **kwargs):
        calls.append(list(tickers))
        return close[list(tickers)], volume[list(tickers)]

    tickers = list(close.columns[:5])
    c1, _ = backtest.load_bars(engine, tickers, date(2024, 1, 1), date(2024, 2, 9), fetch=fetch, chunk=2)
    assert calls == [tickers[:2], tickers[2:4], tickers[4:]]
    assert c1.shape == (30, 5) and c1.dtypes.iloc[0] == np.float32
    assert c1.iloc[-1, 0] == pytest.approx(close.iloc[-1, 0], rel=1e-6)
    c2, _ = backtest.load_bars(engine, tickers, date(2024, 1, 1), date(2024, 2, 9), fetch=fetch)
    assert len(calls) == 3
    pd.testing.assert_frame_equal(c1, c2)
    # 求める期間が大きく延びたら取り直す
    backtest.load_bars(engine, tickers[:1], date(2023, 1, 1), date(2024, 2, 9), fetch=fetch)
    assert calls[-1] == tickers[:1]


def test_run_backtest_end_to_end_with_fakes(engine):
    close, volume = _market(days=520)
    import io

    df = pd.DataFrame(
        {
            "日付": ["20251130"] * N,
            "コード": [c[:4] for c in close.columns if c != "1306.T"],
            "銘柄名": ["x"] * N,
            "市場・商品区分": ["プライム（内国株式）"] * N,
            "33業種コード": ["-"] * N,
            "33業種区分": ["情報・通信業"] * N,
            "17業種コード": ["-"] * N,
            "17業種区分": ["-"] * N,
            "規模コード": ["-"] * N,
            "規模区分": ["-"] * N,
        }
    )
    buf = io.BytesIO()
    df.to_excel(buf, index=False)

    def fetch(tickers, start, end, **kwargs):
        cols = [t for t in tickers if t in close.columns]
        return close[cols], volume[cols]

    result = backtest.run_backtest(
        engine, years=1, universe=N, today=close.index[-1].date(), jpx_list=buf.getvalue(), fetch=fetch
    )
    assert result["months"] >= 3 and result["ic"]["mean"] > 0.3
    assert result["listings"]["count"] == N and result["bars"]["tickers"] == N + 1
    assert "生き残りの偏り" in result["note"]


def _filings(tickers: list[str], drift_rank: dict[str, int]) -> pd.DataFrame:
    """利益の大きい (= PER の低い) 銘柄ほど上がる合成の決算。年に 1 通、2 年分。"""
    rows = []
    for t in tickers:
        y = 0.01 * np.exp(3 * drift_rank[t] / N)
        for submit, end in (("2024-01-15", "2023-12-31"), ("2025-01-15", "2024-12-31")):
            rows.append(
                {
                    "ticker": t, "doc_id": f"{t}-{submit}", "submit_date": submit, "period_end": end,
                    "period_kind": "FY", "net_profit": 1e6 * 100 * y, "equity": 1e6 * 100 * y * 8,
                    "shares_issued": 1e6, "net_sales": 1e8, "prior_net_sales": 1e8,
                    "operating_profit": 1e7, "prior_operating_profit": 1e7,
                }
            )
    return pd.DataFrame(rows)


def test_backtest_v2_adds_fundamental_factors_known_before_the_base_date():
    close, volume = _market(days=520)
    stocks = [c for c in close.columns if c != "1306.T"]
    sectors = pd.Series({c: "情報・通信業" for c in close.columns})
    filings = _filings(stocks, {t: i for i, t in enumerate(stocks)})
    splits = pd.DataFrame(0.0, index=close.index, columns=stocks)
    fund = backtest.Fundamentals(filings, close[stocks], splits)
    rows = backtest.backtest(close, volume, sectors, universe=N, top_n=10, fund=fund)
    summary = backtest.summarize(rows, "s1-v2")
    assert summary["version"] == "s1-v2"
    assert summary["factor_ic"]["earnings_yield"] > 0.3
    assert "log_mcap" in summary["factor_ic"]
    assert summary["fundamental_coverage"] == 1.0
    assert len(summary["ic_halves"]) == 2

    # 提出日が基準日より後の書類は使わない
    late = filings.assign(submit_date="2030-01-01")
    rows = backtest.backtest(close, volume, sectors, universe=N, fund=backtest.Fundamentals(late, close[stocks], splits))
    assert all(r["fundamental_coverage"] == 0.0 for r in rows)


def test_fundamental_frame_applies_splits_after_the_filing():
    idx = pd.bdate_range("2025-01-01", periods=40)
    split_close = pd.DataFrame({"A.T": 50.0}, index=idx)
    splits = pd.DataFrame({"A.T": 0.0}, index=idx)
    splits.loc[idx[30], "A.T"] = 2.0  # 提出の後の 1:2 の分割 (終値は分割後の基準で 50)
    filings = pd.DataFrame(
        [{"ticker": "A.T", "doc_id": "d", "submit_date": "2025-01-10", "period_end": "2024-12-31",
          "period_kind": "FY", "net_profit": 1000.0, "shares_issued": 100.0}]
    )
    got = backtest.fundamental_frame(backtest.Fundamentals(filings, split_close, splits), idx[20], ["A.T"])
    # 時価総額 = 100 株 × 2 × 50 = 10000
    assert got.loc["A.T", "earnings_yield"] == pytest.approx(1000 / 10000)


def test_run_backtest_v2_with_fundamentals_only(engine):
    from sqlalchemy import insert

    from llm_eval.screen_db import fundamentals

    close, volume = _market(days=520)
    stocks = [c for c in close.columns if c != "1306.T"]
    filings = _filings(stocks[:55], {t: i for i, t in enumerate(stocks)})
    import json as _json

    with engine.begin() as conn:
        conn.execute(
            insert(fundamentals),
            [
                {
                    "doc_id": r["doc_id"], "agent_id": i, "ticker": r["ticker"], "doc_type": "120",
                    "submit_date": date.fromisoformat(r["submit_date"]), "period_end": date.fromisoformat(r["period_end"]),
                    "period_kind": "FY", "status": "ok",
                    "values": _json.dumps({k: r[k] for k in ("net_profit", "equity", "shares_issued")}),
                }
                for i, r in enumerate(filings.to_dict("records"))
            ],
        )
    import io

    df = pd.DataFrame(
        {
            "日付": ["20251130"] * N, "コード": [c[:4] for c in stocks], "銘柄名": ["x"] * N,
            "市場・商品区分": ["プライム（内国株式）"] * N, "33業種コード": ["-"] * N, "33業種区分": ["情報・通信業"] * N,
            "17業種コード": ["-"] * N, "17業種区分": ["-"] * N, "規模コード": ["-"] * N, "規模区分": ["-"] * N,
        }
    )
    buf = io.BytesIO()
    df.to_excel(buf, index=False)

    def fetch(tickers, start, end, **kwargs):
        cols = [t for t in tickers if t in close.columns]
        return close[cols], volume[cols]

    split_calls = []

    def split_fetch(tickers, start, end, **kwargs):
        split_calls.append(list(tickers))
        return close[list(tickers)], pd.DataFrame(0.0, index=close.index, columns=list(tickers))

    kwargs = {"years": 1, "universe": N, "today": close.index[-1].date(), "jpx_list": buf.getvalue(), "fetch": fetch}
    v2 = backtest.run_backtest(engine, version="s1-v2", fundamentals_only=True, split_fetch=split_fetch, **kwargs)
    assert v2["version"] == "s1-v2" and v2["fundamentals_only"] is True
    assert v2["months"] >= 3 and v2["fundamental_coverage"] == 1.0
    assert sorted(t for call in split_calls for t in call) == sorted(stocks[:55])
    v1 = backtest.run_backtest(engine, fundamentals_only=True, **kwargs)
    assert v1["version"] == "s1-v1" and "earnings_yield" not in v1["factor_ic"]
    assert all(m["universe_size"] == 55 for m in v1["monthly"])
    with pytest.raises(ValueError):
        backtest.run_backtest(engine, version="s9", **kwargs)
