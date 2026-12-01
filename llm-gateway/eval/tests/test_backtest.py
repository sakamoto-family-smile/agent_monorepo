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
