from datetime import UTC, date, datetime

import pandas as pd
import pytest
from conftest import business_days

from llm_eval.calendar import add_business_days
from llm_eval.prices import TOPIX
from llm_eval.sim.engine import (
    JST,
    Costs,
    Signal,
    Strategy,
    build_legs,
    entry_date_for,
    execute,
    nav_series,
)

WEIGHTS = {"high": 1.0, "medium": 0.6, "low": 0.3}
LONG_ONLY = Strategy("long_only", 1, "long_only", WEIGHTS, ("panel", "user"))
LONG_SHORT = Strategy("long_short", 1, "long_short", WEIGHTS, ("panel", "user"))
EQUAL = Strategy("equal", 1, "equal", {}, ("panel",))
TOPIX_ONLY = Strategy("topix", 1, "topix", {}, ("panel", "user"))

DAYS = business_days(date(2026, 6, 1), date(2027, 2, 26))
BASE = date(2026, 12, 1)
ENTRY = date(2026, 12, 2)
EXIT = add_business_days(BASE, 21)


def _bars(before: float, entry_open: float, after: float, base_close: float | None = None) -> pd.DataFrame:
    """約定日の前は ``before`` で横ばい、約定日の始値は ``entry_open``、約定日の終値から後は ``after``。"""
    rows = {}
    for d in DAYS:
        if d < ENTRY:
            c = base_close if (base_close is not None and d == BASE) else before
            rows[d] = (c, c)
        elif d == ENTRY:
            rows[d] = (entry_open, after)
        else:
            rows[d] = (after, after)
    return pd.DataFrame.from_dict(rows, orient="index", columns=["open", "close"])


def _bars_set(**kw) -> dict:
    return {
        TOPIX: _bars(100, 100, 105),
        "A.T": _bars(1000, 1000, 1100, **kw),
        "B.T": _bars(500, 500, 450),
    }


def _signal(rid, ticker, stance, confidence="high", scope="panel", created=None):
    return Signal(
        report_id=rid,
        ticker=ticker,
        created_at=created or datetime(2026, 12, 1, 18, 0, tzinfo=JST),
        stance=stance,
        confidence=confidence,
        scope=scope,
        base_date=BASE,
        end_date=EXIT,
    )


def test_entry_is_first_open_after_the_analysis():
    days = business_days(date(2026, 11, 27), date(2027, 1, 8))
    # 寄り付き前の分析はその日の始値、場中・引け後は翌営業日の始値
    assert entry_date_for(datetime(2026, 12, 1, 8, 59, tzinfo=JST), days) == date(2026, 12, 1)
    assert entry_date_for(datetime(2026, 12, 1, 10, 0, tzinfo=JST), days) == date(2026, 12, 2)
    # 金曜の引け後 → 月曜
    assert entry_date_for(datetime(2026, 12, 4, 16, 0, tzinfo=JST), days) == date(2026, 12, 7)
    # 年末年始の休みの前 → 大発会
    assert entry_date_for(datetime(2026, 12, 30, 16, 0, tzinfo=JST), days) == date(2027, 1, 4)
    # created_at は UTC で来る (SQLite の CURRENT_TIMESTAMP)
    assert entry_date_for(datetime(2026, 12, 1, 0, 30, tzinfo=UTC), days) == date(2026, 12, 2)


def test_long_only_matches_hand_calculation():
    bars = _bars_set()
    sigs = [_signal(1, "A.T", "bullish", "high"), _signal(2, "B.T", "bearish", "medium")]
    execs, skipped = execute(sigs, bars, DAYS[-1])
    assert not skipped and all(e.entry_date == ENTRY and e.exit_date == EXIT and e.closed for e in execs)
    # 元本 400,000 → 組 100,000 → 1 銘柄 50,000
    legs = build_legs(LONG_ONLY, execs, "panel", DAYS[-1], Costs(), 400_000, 100_000)
    by = {(leg.ticker, leg.role): leg for leg in legs}
    a = by[("A.T", "signal")]
    assert a.shares == 50 and a.pnl == pytest.approx(50 * 100 - 0.001 * (50_000 + 55_000))
    # A の枠は使い切ったので 1306.T は B の枠の分だけ
    fill = by[(TOPIX, "fill")]
    assert fill.shares == 500 and fill.pnl == pytest.approx(500 * 5 - 0.001 * (50_000 + 52_500))
    assert len(legs) == 2
    total = sum(leg.pnl for leg in legs)
    assert total == pytest.approx(4895 + 2397.5)
    nav = nav_series(legs, bars, 400_000, DAYS[-1])
    assert nav["nav"].iloc[-1] == pytest.approx(400_000 + total)
    assert nav.index[0] == ENTRY and nav["positions"].iloc[0] == 2 and nav["positions"].iloc[-1] == 0


def test_long_short_hedges_with_beta_and_charges_short_fee():
    bars = _bars_set()
    sigs = [_signal(1, "A.T", "bullish", "high"), _signal(2, "B.T", "bearish", "medium")]
    execs, _ = execute(sigs, bars, DAYS[-1])
    assert all(e.beta == 1.0 for e in execs)  # 横ばいの履歴では β は 1
    legs = build_legs(LONG_SHORT, execs, "panel", DAYS[-1], Costs(), 400_000, 100_000)
    by = {(leg.report_id, leg.ticker): leg for leg in legs}
    held = (EXIT - ENTRY).days
    a, a_hedge = by[(1, "A.T")], by[(1, TOPIX)]
    b, b_hedge = by[(2, "B.T")], by[(2, TOPIX)]
    assert (a.side, a.shares, a_hedge.side, a_hedge.shares) == (1, 50, -1, 500)
    assert (b.side, b.shares, b_hedge.side, b_hedge.shares) == (-1, 60, 1, 300)
    assert a_hedge.fee == pytest.approx(0.0115 * 50_000 * held / 365)
    assert b.pnl == pytest.approx(60 * 50 - 0.001 * (30_000 + 27_000) - 0.0115 * 30_000 * held / 365)
    assert b_hedge.pnl == pytest.approx(300 * 5 - 0.001 * (30_000 + 31_500))
    assert a.fee == 0 and b_hedge.fee == 0


def test_baselines_and_lot_rounding():
    bars = _bars_set()
    sigs = [_signal(1, "A.T", "bullish"), _signal(2, "B.T", "neutral")]
    execs, _ = execute(sigs, bars, DAYS[-1])
    eq = build_legs(EQUAL, execs, "panel", DAYS[-1], Costs(), 400_000, 100_000)
    assert {(leg.ticker, leg.shares) for leg in eq} == {("A.T", 50), ("B.T", 100)}
    tp = build_legs(TOPIX_ONLY, execs, "panel", DAYS[-1], Costs(), 400_000, 100_000)
    assert [leg.shares for leg in tp] == [500, 500]
    # 100 株単位だと A (1,000 円) は 50,000 円の枠で買えないので、枠はすべて 1306.T
    lo = build_legs(LONG_ONLY, execs, "panel", DAYS[-1], Costs(lot=100), 400_000, 100_000)
    assert {(leg.ticker, leg.shares) for leg in lo} == {(TOPIX, 500)}


def test_open_position_is_marked_at_latest_close_without_exit_cost():
    bars = _bars_set()
    as_of = add_business_days(ENTRY, 5)
    execs, _ = execute([_signal(1, "A.T", "bullish")], bars, as_of)
    assert not execs[0].closed and execs[0].exit_date == EXIT
    leg = build_legs(LONG_ONLY, execs, "user", as_of, Costs(), 0, 10_000)[0]
    assert leg.shares == 10 and leg.cost_exit == 0 and leg.pnl == pytest.approx(10 * 100 - 10)


def test_gap_is_the_overnight_move_from_the_base_close():
    bars = _bars_set(base_close=990.0)
    execs, _ = execute([_signal(1, "A.T", "bullish")], bars, DAYS[-1])
    assert execs[0].base_close == 990.0
    leg = build_legs(LONG_ONLY, execs, "user", DAYS[-1], Costs(), 0, 10_000)[0]
    assert leg.gap == pytest.approx(-10 * (1000 - 990))


def test_cohort_slots_split_capital_by_quarter_and_names():
    bars = _bars_set()
    later = datetime(2026, 12, 8, 18, 0, tzinfo=JST)
    sigs = [
        _signal(1, "A.T", "bullish"),
        _signal(2, "B.T", "bullish"),
        _signal(3, "A.T", "bullish", created=later),
    ]
    execs, _ = execute(sigs, bars, DAYS[-1])
    legs = build_legs(EQUAL, execs, "panel", DAYS[-1], Costs(), 400_000, 0)
    shares = {leg.report_id: leg.shares for leg in legs if leg.role == "signal"}
    # 12/2 の組は 2 銘柄で 50,000 ずつ、12/9 の組は 1 銘柄で 100,000
    assert shares == {1: 50, 2: 100, 3: 90}


def test_skips_pending_and_missing_prices():
    bars = _bars_set()
    sigs = [
        _signal(1, "X.T", "bullish"),  # 日足がない
        _signal(2, "A.T", "bullish", created=datetime(2027, 3, 1, 18, 0, tzinfo=JST)),  # まだ寄り付いていない
        _signal(3, "A.T", "unknown"),
    ]
    execs, skipped = execute(sigs, bars, DAYS[-1])
    assert execs == [] and skipped == {1: "no_open", 2: "pending", 3: "no_stance"}
