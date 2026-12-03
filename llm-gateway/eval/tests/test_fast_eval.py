"""詳細レポートの評価を早める (PROPOSAL-0020 §4.5): A1 の 5 営業日の採点、B1 の個別部分、B2 の候補の中での比較。"""

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import numpy as np
import pandas as pd
import pytest
from conftest import FakeData, business_days, random_walk
from sqlalchemy import insert, select

from llm_eval import fast_eval, ingest
from llm_eval.calendar import add_business_days
from llm_eval.db import outcomes, report_snapshots
from llm_eval.fast_db import outcomes_resid, outcomes_short, report_extras
from llm_eval.prices import TOPIX

BASE = date(2026, 6, 1)
TICKER = "6702.T"


def _report(i, **kw):
    r = {
        "id": i, "ticker": TICKER, "company_name": "富士通", "created_at": "2026-06-01T09:00:00",
        "report_text": "本文\n短期判断（5営業日）: 強気 / 確信度: 高\n総合判断: 中立 / 確信度: 中",
        "trace_id": "b" * 32, "llm_model": "stock-analysis", "stance": "neutral", "confidence": "medium",
        "base_date": BASE.isoformat(), "base_close": 3000.0, "forecast_horizon_days": 21,
        "forecast_end_date": add_business_days(BASE, 21).isoformat(),
        "forecast_bands": {"10": 2800.0, "50": 3000.0, "90": 3200.0},
        "run_kind": "user", "prompt_version": "abc", "code_version": "x", "input_status": {},
        "stance_5d": "bullish", "confidence_5d": "high", "as_of": None,
    }
    r.update(kw)
    return r


def _client(reports):
    def handler(request: httpx.Request) -> httpx.Response:
        since = int(request.url.params["since_id"])
        rest = [r for r in reports if r["id"] > since]
        return httpx.Response(200, json={"reports": rest, "next_since_id": rest[-1]["id"] if rest else since})

    return httpx.Client(base_url="http://agent", transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# 取り込み
# ---------------------------------------------------------------------------


def test_extras_row():
    row = fast_eval.extras_row(_report(1))
    assert row["stance_5d"] == "bullish" and row["short_status"] == "pending"
    assert row["end_date_5d"] == add_business_days(BASE, 5)
    assert fast_eval.extras_row(_report(1, stance_5d=None, confidence_5d=None)) is None
    backfill = fast_eval.extras_row(_report(1, stance_5d=None, run_kind="backfill", as_of="2026-08-07"))
    assert backfill["as_of"] == date(2026, 8, 7) and backfill["short_status"] == "none"


def test_ingest_stores_extras_and_backfill_is_scored_but_not_stale(engine):
    reports = [
        _report(1),
        _report(2, run_kind="backfill", as_of="2026-08-07", created_at="2026-12-01T00:00:00",
                base_date="2026-08-07", forecast_end_date="2026-09-07"),
    ]
    assert ingest.ingest(engine, _client(reports)) == 2
    with engine.connect() as conn:
        extras = {r.report_id: r for r in conn.execute(select(report_extras))}
        status = dict(conn.execute(select(report_snapshots.c.report_id, report_snapshots.c.score_status)).all())
        from llm_eval.db import report_checks

        stale = dict(conn.execute(select(report_checks.c.report_id, report_checks.c.stale_input)).all())
    assert extras[1].stance_5d == "bullish" and extras[2].as_of == date(2026, 8, 7)
    assert status == {1: "pending", 2: "pending"}
    assert stale[2] is False  # 過去の日付の分析は基準日が古くて正しい


# ---------------------------------------------------------------------------
# A1. 5 営業日の採点
# ---------------------------------------------------------------------------


def _market(jump: float = 0.0):
    days = business_days(date(2025, 1, 1), date(2026, 9, 30))
    rng = np.random.default_rng(3)
    b = rng.normal(0.0002, 0.01, len(days))
    s = b + rng.normal(0, 0.01, len(days))
    if jump:
        s[days.index(add_business_days(BASE, 1))] += jump
    return FakeData(series={TOPIX: random_walk(days, 2500, b), TICKER: random_walk(days, 3000, s)})


def _seed_short(engine, stance="bullish"):
    with engine.begin() as conn:
        row = ingest.snapshot_row(_report(1, stance_5d=stance))
        conn.execute(insert(report_snapshots).values(**row))
        conn.execute(insert(report_extras).values(**fast_eval.extras_row(_report(1, stance_5d=stance))))


def test_short_scoring_waits_for_the_fifth_day_then_scores(engine):
    _seed_short(engine)
    data = _market(jump=0.15)
    end5 = add_business_days(BASE, 5)
    early = datetime(end5.year, end5.month, end5.day, 0, 0, tzinfo=UTC)  # JST 9:00、引け前
    assert fast_eval.score_short_due(engine, data, 0.44, now=early)["not_due"] == 1
    counts = fast_eval.score_short_due(engine, data, 0.44, now=datetime(2026, 7, 1, tzinfo=UTC))
    assert counts["scored"] == 1
    with engine.connect() as conn:
        out = conn.execute(select(outcomes_short)).one()._mapping
        status = conn.execute(select(report_extras.c.short_status)).scalar()
    s, b = data.series[TICKER], data.series[TOPIX]
    assert out["ret_abs"] == pytest.approx(s[end5] / s[BASE] - 1)
    assert out["excess"] == pytest.approx(out["ret_abs"] - (b[end5] / b[BASE] - 1))
    assert out["actual_rel"] == "bullish" and out["hit_rel"] is True
    assert out["brier_model"] < out["brier_base"]
    assert status == "scored"
    # 2 度は採点しない
    assert fast_eval.score_short_due(engine, data, 0.44, now=datetime(2026, 7, 2, tzinfo=UTC))["scored"] == 0


# ---------------------------------------------------------------------------
# B1. 個別部分
# ---------------------------------------------------------------------------


def _universe(n=120, jump=0.2):
    """4 業種 × 30 銘柄。基準日の後、業種ごとに違う向きに動き、TICKER だけが jump 余分に上がる。"""
    idx = pd.bdate_range("2025-01-01", "2026-07-31")
    rng = np.random.default_rng(7)
    tickers = [TICKER] + [f"{2000 + i}.T" for i in range(n - 1)]
    sectors = pd.Series({t: f"業種{i % 4}" for i, t in enumerate(tickers)})
    base_i = idx.get_loc(pd.Timestamp(BASE))
    drift = {f"業種{k}": d for k, d in enumerate([0.004, -0.004, 0.002, -0.002])}
    rets = rng.normal(0, 0.01, (len(idx), n))
    for j, t in enumerate(tickers):
        rets[base_i + 1 :, j] += drift[sectors[t]]
    rets[base_i + 1, 0] += jump
    close = pd.DataFrame(100 * np.cumprod(1 + rets, axis=0), index=idx, columns=tickers)
    close[TOPIX] = 2000.0
    volume = pd.DataFrame(1e6, index=idx, columns=close.columns)
    return close, volume, sectors


def test_residualize_removes_sector_moves_and_keeps_the_stock_specific_jump():
    close, volume, sectors = _universe()
    end = add_business_days(BASE, 21)
    res = fast_eval.residualize(close, volume, sectors, BASE, end, [TICKER, "2001.T"])
    assert res.n_universe >= 100 and res.r2 > 0.5
    excess, fitted, resid = res.values[TICKER]
    assert excess == pytest.approx(fitted + resid)
    assert resid == pytest.approx(0.2, abs=0.08)  # 業種 0 の動き (約 +8%) は除かれ、上乗せの分が残る
    assert abs(res.values["2001.T"][2]) < 0.08


def test_score_resid_due_uses_band_idio_and_marks_unscorable(engine):
    close, volume, sectors = _universe()
    end = add_business_days(BASE, 21)
    with engine.begin() as conn:
        for rid, ticker in ((1, TICKER), (2, "AAPL")):
            row = ingest.snapshot_row(_report(rid, ticker=ticker, stance="bullish"))
            row["score_status"] = "scored"
            conn.execute(insert(report_snapshots).values(**row))
            conn.execute(insert(outcomes).values(
                report_id=rid, scored_at=datetime.now(UTC), benchmark=TOPIX, end_close=1.0, ret_abs=0.0,
                ret_bench=0.0, k=0.44, band_idio=0.03,
            ))

    def bars(tickers, start, stop):
        return close.loc[: pd.Timestamp(stop)], volume.loc[: pd.Timestamp(stop)]

    counts = fast_eval.score_resid_due(engine, bars, sectors)
    assert counts == {"scored": 1, "unscorable": 1}
    with engine.connect() as conn:
        rows = {r.report_id: r for r in conn.execute(select(outcomes_resid))}
    assert rows[1].actual_resid == "bullish" and rows[1].hit_resid is True and rows[1].band == 0.03
    assert rows[2].resid is None and "TSE" in rows[2].note
    assert fast_eval.score_resid_due(engine, bars, sectors) == {}
    assert end  # 期日は outcomes の end_date を使う


# ---------------------------------------------------------------------------
# B2. 候補の中での比較
# ---------------------------------------------------------------------------


def test_cross_week_ic_and_long_short():
    rows = []
    for w in range(6):
        base = date(2026, 8, 7 + 7 * w) if w < 3 else date(2026, 9, 4 + 7 * (w - 3))
        for i, stance in enumerate(["bullish"] * 4 + ["neutral"] * 4 + ["bearish"] * 4):
            ret = {"bullish": 0.03, "neutral": 0.0, "bearish": -0.02}[stance] + 0.001 * i
            rows.append({"base_date": base, "stance": stance, "confidence": "high", "ret": ret})
    out = fast_eval.cross_week(rows, "stance", "confidence", "ret", lags=4)
    assert out["weeks"] == 6
    assert out["ic"]["mean"] > 0.8
    assert out["long_short"]["mean"] == pytest.approx(0.05 - 0.008, abs=0.002)


def test_cross_week_skips_weeks_with_too_few_or_constant_scores():
    rows = [{"base_date": BASE, "stance": "bullish", "confidence": "high", "ret": 0.01 * i} for i in range(8)]
    rows += [{"base_date": date(2026, 6, 8), "stance": "bullish", "confidence": "high", "ret": 0.0}]
    assert fast_eval.cross_week(rows, "stance", "confidence", "ret", lags=4)["weeks"] == 0


def test_summary_separates_forward_and_backfill(engine):
    _seed_short(engine)
    fast_eval.score_short_due(engine, _market(jump=0.15), 0.44, now=datetime(2026, 7, 1, tzinfo=UTC))
    with engine.begin() as conn:
        row = ingest.snapshot_row(_report(2, run_kind="backfill", as_of="2026-08-07"))
        conn.execute(insert(report_snapshots).values(**row))
    out = fast_eval.summary(engine)
    assert set(out) == {"forward", "backfill"}
    assert out["forward"]["a1_short"]["n"] == 1
    assert out["forward"]["a1_short"]["hit_rel"]["rate"] == 1.0
    assert out["backfill"]["a1_short"]["n"] == 0
    assert json.dumps(out, default=str)


def test_residualize_uses_value_and_size_when_given():
    """業種と関係なく、割安な銘柄ほど上がる動きは、割安さを足すと説明できる分に入る。"""
    close, volume, sectors = _universe(jump=0.0)
    names = [c for c in close.columns if c != TOPIX]
    rng = np.random.default_rng(3)
    value = pd.Series(rng.normal(0, 1, len(names)), index=names)
    base_i = close.index.get_loc(pd.Timestamp(BASE))
    close.iloc[base_i + 1 :, : len(names)] *= np.exp(0.03 * value.to_numpy())
    end = add_business_days(BASE, 21)
    plain = fast_eval.residualize(close, volume, sectors, BASE, end, names[:5])
    extra = pd.DataFrame({"earnings_yield": value, "book_yield": np.nan, "log_mcap": 1.0})
    with_value = fast_eval.residualize(close, volume, sectors, BASE, end, names[:5], extra=extra)
    assert with_value.r2 > plain.r2 + 0.1
    # 値のない銘柄が多い列 (book_yield)・ばらつきのない列 (log_mcap) があっても計算できる
    assert set(with_value.values) == set(names[:5])


def test_stage1_extra_reads_the_latest_v2_run_within_a_week(engine):
    import json

    from llm_eval.screen_db import screen_runs, screen_snapshots

    def run(run_id, version, base):
        with engine.begin() as conn:
            conn.execute(insert(screen_runs).values(
                run_id=run_id, stage=1, version=version, base_date=base, end_date=base, week_end=True,
                status="pending", ingested_at=datetime.now(UTC),
            ))
            conn.execute(insert(screen_snapshots).values(
                run_id=run_id, ticker=TICKER, factors=json.dumps({"earnings_yield": run_id / 10, "log_mcap": 20.0}),
            ))

    assert fast_eval.stage1_extra(engine, BASE) is None
    run(1, "s1-v1", BASE)
    run(2, "s1-v2", BASE - timedelta(days=3))
    run(3, "s1-v2", BASE - timedelta(days=20))
    got = fast_eval.stage1_extra(engine, BASE)
    assert got.loc[TICKER, "earnings_yield"] == pytest.approx(0.2)
    assert got.loc[TICKER, "log_mcap"] == 20.0
    assert fast_eval.stage1_extra(engine, BASE - timedelta(days=15)).loc[TICKER, "earnings_yield"] == pytest.approx(0.3)
    assert fast_eval.stage1_extra(engine, BASE + timedelta(days=30)) is None
