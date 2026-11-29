from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from test_weekly import TODAY, _seed

from llm_eval import checks, ingest, replay, weekly
from llm_eval.db import drift_checks, report_snapshots


def _replay(i, day, stance, *, sid="2026Q4:6702.T", prompt="rrr"):
    created = datetime(day.year, day.month, day.day, 0, 30, tzinfo=UTC)  # JST 09:30
    return ingest.snapshot_row(
        {
            "id": i, "ticker": sid.split(":")[1], "created_at": created.isoformat(), "stance": stance,
            "confidence": "medium", "base_date": "2026-09-25", "base_close": 3000.0,
            "forecast_bands": {"10": 2700.0, "90": 3300.0}, "run_kind": "replay", "prompt_version": prompt,
            "input_status": {"snapshot_id": sid, "tool_calls": {"Read": 1}},
        }
    )


def test_replay_reports_are_not_scored_and_not_stale():
    row = _replay(1, TODAY, "bullish")
    assert row["score_status"] == "replay"
    report = {"id": 1, "ticker": "6702.T", "created_at": "2026-11-28T00:30:00", "run_kind": "replay",
              "base_date": "2026-09-25", "stance": "bullish", "report_text": "本文"}
    assert checks.check_report(report)["stale_input"] is False
    assert checks.check_report({**report, "run_kind": "panel"})["stale_input"] is True


def test_pairs_compare_consecutive_runs_of_the_same_input():
    snaps = [
        {**_replay(1, TODAY - timedelta(days=14), "bullish"), "day": TODAY - timedelta(days=14),
         "input_status": {"snapshot_id": "a"}},
        {**_replay(3, TODAY - timedelta(days=7), "bearish"), "day": TODAY - timedelta(days=7),
         "input_status": {"snapshot_id": "a"}},
        {**_replay(5, TODAY, "bearish"), "day": TODAY, "input_status": {"snapshot_id": "a"}},
        {**_replay(2, TODAY, "bullish"), "day": TODAY, "input_status": {"snapshot_id": "b"}},
    ]
    pairs = replay.replay_pairs(snaps)
    assert [(p["from"], p["to"], p["changed"]) for p in pairs] == [
        ("bullish", "bearish", True), ("bearish", "bearish", False)
    ]


def test_weekly_flags_unstable_replays(engine):
    rows, i = [], 1
    for t, sid in enumerate(["2026Q4:6702.T", "2026Q4:4307.T", "2026Q4:8035.T", "2026Q4:7203.T", "2026Q4:8306.T"]):
        for w in range(4, -1, -1):
            day = TODAY - timedelta(days=7 * w)
            # 3 銘柄は毎週判断が入れ替わる、2 銘柄は変わらない
            stance = ("bullish", "bearish")[w % 2] if t < 3 else "neutral"
            rows.append(_replay(i, day, stance, sid=sid))
            i += 1
    _seed(engine, rows)
    text = weekly.run_weekly(engine, TODAY, lambda t: True)
    assert "■ 再実行: 同じ入力で判断が変わった割合 60%（直近 4 週 20 組）" in text
    assert "再実行で、同じ入力なのに判断が変わった割合が 60%" in text
    # 再実行は利用者・パネルの割合の検査に混ぜない
    assert "判断の割合が変化" not in text
    with engine.connect() as conn:
        row = conn.execute(select(drift_checks).where(drift_checks.c.check == "replay_change")).one()
        assert row.alert and row.n == 20
        assert conn.execute(select(report_snapshots.c.score_status).distinct()).scalars().all() == ["replay"]


def test_few_replays_are_not_judged(engine):
    _seed(engine, [_replay(1, TODAY - timedelta(days=7), "bullish"), _replay(2, TODAY, "bearish")])
    text = weekly.run_weekly(engine, TODAY, lambda t: True)
    assert "■ ドリフト: 異常なし" in text
    with engine.connect() as conn:
        row = conn.execute(select(drift_checks).where(drift_checks.c.check == "replay_change")).one()
        assert not row.alert and row.value == 1.0




def test_alternating_panel_and_replay_is_not_a_version_change(engine):
    base = {"ticker": "6702.T", "llm_model": "stock-analysis", "created_at": "2026-11-28T00:30:00"}
    reports = [
        {**base, "id": 1, "run_kind": "panel", "prompt_version": "ppp"},
        {**base, "id": 2, "run_kind": "replay", "prompt_version": "rrr"},
        {**base, "id": 3, "run_kind": "panel", "prompt_version": "ppp"},
        {**base, "id": 4, "run_kind": "replay", "prompt_version": "rrr"},
    ]
    assert [ingest.record_version_change(engine, r) for r in reports] == [False, False, False, False]
    assert ingest.record_version_change(engine, {**base, "id": 5, "run_kind": "replay", "prompt_version": "r2"})


def test_summary_names_replay_runs(engine):
    _seed(engine, [_replay(1, TODAY, "bullish")])
    assert "再実行 1 件" in weekly.run_weekly(engine, TODAY, lambda t: True)
