import json
from datetime import UTC, date, datetime

import numpy as np
import pytest
from conftest import FakeData, business_days, random_walk
from sqlalchemy import insert, select

from llm_eval import scoring
from llm_eval.calendar import add_business_days
from llm_eval.db import disturbances, outcomes, report_snapshots
from llm_eval.prices import TOPIX, USDJPY

BASE = date(2026, 6, 1)
END = add_business_days(BASE, 21)
TICKER = "6702.T"  # 業種 ETF は 1625.T


def _market(seed=1, jump: float = 0.0):
    """TOPIX・業種・銘柄 (β=1.2) の終値。``jump`` を基準日の翌営業日に銘柄だけに足す。"""
    days = business_days(date(2022, 6, 1), date(2026, 9, 30))
    rng = np.random.default_rng(seed)
    b = rng.normal(0.0003, 0.01, len(days))
    sec = b + rng.normal(0, 0.004, len(days))
    s = 1.2 * b + (sec - b) + rng.normal(0, 0.008, len(days))
    if jump:
        s[days.index(add_business_days(BASE, 1))] += jump
    fx = rng.normal(0, 0.003, len(days))
    return FakeData(
        series={
            TOPIX: random_walk(days, 2500, b),
            "1625.T": random_walk(days, 5000, sec),
            TICKER: random_walk(days, 3000, s),
            USDJPY: random_walk(days, 150, fx),
        },
        earnings={TICKER: [date(2026, 4, 28), date(2026, 7, 30)]},
    )


def _snapshot(data, stance="bullish", confidence="medium", width=0.08, **kw):
    base_close = float(data.series[TICKER][BASE])
    bands = {
        "10": base_close * (1 - width), "25": base_close * (1 - width / 2), "50": base_close,
        "75": base_close * (1 + width / 2), "90": base_close * (1 + width),
    }
    snap = {
        "report_id": 1, "ticker": TICKER, "trace_id": "a" * 32, "stance": stance,
        "confidence": confidence, "base_date": BASE, "base_close": base_close,
        "horizon_days": 21, "end_date": END, "bands": json.dumps(bands),
        "score_status": "pending", "score_attempts": 0, "run_kind": "user",
        "ingested_at": datetime.now(UTC),
    }
    snap.update(kw)
    return snap


def test_returns_and_decomposition_match_prices():
    data = _market()
    out, _ = scoring.score_report(_snapshot(data), data, k=0.43)
    s, b, x = (data.series[t] for t in (TICKER, TOPIX, "1625.T"))
    assert out["ret_abs"] == pytest.approx(s[END] / s[BASE] - 1)
    assert out["ret_bench"] == pytest.approx(b[END] / b[BASE] - 1)
    assert out["ret_sector"] == pytest.approx(x[END] / x[BASE] - 1)
    assert out["part_market"] + out["part_sector"] + out["part_idio"] == pytest.approx(out["ret_abs"])
    assert out["beta"] == pytest.approx(1.2, abs=0.25)
    assert out["benchmark"] == TOPIX and out["sector_etf"] == "1625.T"


def test_big_jump_is_bullish_and_outside_band():
    data = _market(jump=0.30)
    out, dist = scoring.score_report(_snapshot(data, stance="bullish"), data, k=0.43)
    assert out["actual_rel"] == "bullish" and out["hit_rel"] is True
    assert out["actual_idio"] == "bullish"
    assert out["band_hit_80"] is False and out["pit"] == pytest.approx(0.95)
    # 決算 (4/28・7/30) は期間 (6/1, 6/30] の外なので、個別部分の外れは要因不明
    assert dist["earnings"] is False and dist["primary_cause"] == "unknown"
    assert out["crps_model"] > 0


def test_earnings_tag_uses_window_and_primary_cause():
    data = _market(jump=0.30)
    data.earnings[TICKER] = [date(2026, 6, 2)]
    _, dist = scoring.score_report(_snapshot(data), data, k=0.43)
    assert dist["earnings"] is True
    assert dist["primary_cause"] == "earnings"
    data.earnings[TICKER] = [BASE, add_business_days(END, 1)]  # 基準日当日と期間後は含めない
    _, dist = scoring.score_report(_snapshot(data), data, k=0.43)
    assert dist["earnings"] is False and dist["primary_cause"] == "unknown"


def test_wrong_stance_scores_worse_brier():
    data = _market(jump=0.30)
    right, _ = scoring.score_report(_snapshot(data, stance="bullish", confidence="high"), data, k=0.43)
    wrong, _ = scoring.score_report(_snapshot(data, stance="bearish", confidence="high"), data, k=0.43)
    assert right["brier_model"] < right["brier_base"] < wrong["brier_model"]
    assert wrong["hit_rel"] is False


def test_bands_only_report_has_no_direction_scores():
    data = _market()
    out, _ = scoring.score_report(_snapshot(data, stance=None), data, k=0.43)
    assert out["hit_rel"] is None and out["brier_model"] is None
    assert out["band_hit_80"] is not None


def test_missing_end_close_is_not_ready():
    data = _market()
    data.series[TICKER] = data.series[TICKER][data.series[TICKER].index < END]
    with pytest.raises(scoring.NotReady):
        scoring.score_report(_snapshot(data), data, k=0.43)


def test_short_history_is_unscorable():
    data = _market()
    s = data.series[TICKER]
    data.series[TICKER] = s[s.index >= date(2026, 4, 1)]
    with pytest.raises(scoring.Unscorable):
        scoring.score_report(_snapshot(data), data, k=0.43)


def test_us_ticker_uses_sp500_and_no_sector():
    assert scoring.benchmark_for("AAPL") == "^GSPC"
    assert scoring.benchmark_for("7203.T") == TOPIX


@pytest.mark.parametrize(
    "now_jst,market,expected",
    [
        ("2026-06-30T15:59", "TSE", False),
        ("2026-06-30T16:00", "TSE", True),
        ("2026-07-01T06:59", "NYSE", False),
        ("2026-07-01T07:00", "NYSE", True),
    ],
)
def test_is_due_waits_for_close(now_jst, market, expected):
    now = datetime.fromisoformat(now_jst).replace(tzinfo=scoring.JST)
    assert scoring.is_due(date(2026, 6, 30), market, now) is expected


def test_score_due_updates_statuses(engine):
    data = _market()
    snap = _snapshot(data)
    later = _snapshot(data, report_id=2, end_date=date(2026, 12, 28))
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots), [snap, later])
    now = datetime(2026, 7, 1, 12, tzinfo=UTC)
    counts = scoring.score_due(engine, data, 0.43, now=now)
    assert counts["scored"] == 1 and counts["not_due"] == 1
    with engine.connect() as conn:
        status = dict(conn.execute(select(report_snapshots.c.report_id, report_snapshots.c.score_status)).all())
        assert status == {1: "scored", 2: "pending"}
        assert conn.scalar(select(outcomes.c.report_id)) == 1
        assert conn.scalar(select(disturbances.c.report_id)) == 1
    # 2 回目は採点済みを飛ばす
    assert scoring.score_due(engine, data, 0.43, now=now)["scored"] == 0


def test_score_due_retries_when_data_missing(engine):
    data = _market()
    data.series.pop(TICKER)
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots), [_snapshot(_market())])
    now = datetime(2026, 7, 1, 12, tzinfo=UTC)
    assert scoring.score_due(engine, data, 0.43, now=now)["not_ready"] == 1
    with engine.connect() as conn:
        row = conn.execute(select(report_snapshots)).one()._mapping
    assert row["score_status"] == "pending" and row["score_attempts"] == 1


def test_drop_outliers_removes_bad_split_adjustment():
    import pandas as pd

    from llm_eval.prices import drop_outliers

    days = business_days(date(2026, 3, 16), date(2026, 4, 10))
    close = [3000.0 + i for i in range(len(days))]
    i = days.index(date(2026, 3, 30))
    close[i] /= 10
    close[i + 1] /= 10
    df = pd.DataFrame({"Close": close}, index=days)
    kept = drop_outliers(df, "1306.T")
    assert date(2026, 3, 30) not in kept.index and date(2026, 3, 31) not in kept.index
    assert len(kept) == len(days) - 2
    assert kept["Close"].pct_change().abs().max() < 0.01
