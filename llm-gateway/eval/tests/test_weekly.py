import json
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
from conftest import FakeData, business_days
from sqlalchemy import insert, select

from llm_eval import ingest, weekly
from llm_eval.db import (
    disturbances,
    drift_checks,
    outcomes,
    report_checks,
    report_snapshots,
)

TODAY = date(2026, 11, 28)  # 土曜


def _snap(i, day, *, stance="neutral", confidence="medium", run_kind="user", status=None, length=4000):
    created = datetime(day.year, day.month, day.day, 3, 0, tzinfo=UTC)  # JST 12:00
    row = ingest.snapshot_row(
        {
            "id": i, "ticker": "6702.T", "company_name": "富士通", "created_at": created.isoformat(),
            "report_text": "x" * length, "trace_id": f"{i:032x}", "stance": stance, "confidence": confidence,
            "base_date": (day - timedelta(days=1)).isoformat(), "base_close": 3000.0,
            "forecast_bands": {"10": 2700.0, "90": 3300.0}, "run_kind": run_kind,
            "input_status": status or {"edinet_ok": True, "tool_calls": {"Read": 3}, "cost_usd": 0.4},
        }
    )
    return row


def _seed(engine, rows):
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots), rows)


def _week_days(n_weeks_back: int, per_day: int):
    """TODAY から n 週前までの、1 日あたり per_day 件の日付。"""
    days = []
    for d in range(1, 7 * n_weeks_back + 1):
        days.extend([TODAY - timedelta(days=d - 1)] * per_day)
    return days


def _topix():
    days = business_days(date(2026, 8, 1), TODAY)
    return pd.Series(np.linspace(2800, 2900, len(days)), index=days)


def test_weekly_flags_stance_shift_and_reports_topix_context(engine):
    rows = []
    for i, day in enumerate(_week_days(9, 3), start=1):
        recent = day > TODAY - timedelta(days=7)
        # 前の 8 週は 3 区分が均等、今週は弱気ばかり
        stance = "bearish" if recent else ("bullish", "neutral", "bearish")[i % 3]
        rows.append(_snap(i, day, stance=stance))
    _seed(engine, rows)
    sent = []
    text = weekly.run_weekly(engine, TODAY, lambda t: sent.append(t) or True, data=FakeData({"1306.T": _topix()}))
    assert sent == [text]
    assert "判断の割合が変化（利用者" in text
    assert "TOPIX 今週" in text
    with engine.connect() as conn:
        row = conn.execute(
            select(drift_checks).where(drift_checks.c.check == "stance_mix", drift_checks.c.scope == "user")
        ).one()
    assert row.alert and row.notified and row.value < 0.01
    assert json.loads(row.detail)["recent"]["bearish"] == 1.0


def test_weekly_without_change_reports_no_drift(engine):
    rows = [
        _snap(i, day, stance=("bullish", "neutral", "bearish")[i % 3], confidence=("high", "medium", "low")[i % 3])
        for i, day in enumerate(_week_days(9, 3), start=1)
    ]
    _seed(engine, rows)
    text = weekly.run_weekly(engine, TODAY, lambda t: True)
    assert "■ ドリフト: 異常なし" in text
    with engine.connect() as conn:
        assert not any(r.alert for r in conn.execute(select(drift_checks)))


def test_weekly_psi_flags_cost_jump(engine):
    rows = []
    for i, day in enumerate(_week_days(9, 3), start=1):
        recent = day > TODAY - timedelta(days=7)
        cost = (1.2 if recent else 0.4) + (i % 7) * 0.01
        rows.append(_snap(i, day, status={"edinet_ok": True, "tool_calls": {"Read": 3}, "cost_usd": cost}))
    _seed(engine, rows)
    text = weekly.run_weekly(engine, TODAY, lambda t: True)
    assert "費用の分布が変化" in text
    assert "レポートの長さの分布が変化" not in text


def _scored(engine, i, end, *, hit80, cause=None, brier=(0.5, 0.6)):
    snap = _snap(i, end - timedelta(days=30))
    snap["end_date"] = end
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots), [snap])
        conn.execute(
            insert(outcomes).values(
                report_id=i, scored_at=datetime.now(UTC), benchmark="1306.T", end_close=3000.0, ret_abs=-0.12,
                ret_bench=0.01, k=0.44, hit_rel=False, hit_abs=False, band_hit_80=hit80, band_hit_50=hit80,
                brier_model=brier[0], brier_base=brier[1], crps_model=1.0, crps_base=1.1, langfuse_posted=True,
            )
        )
        conn.execute(insert(disturbances).values(report_id=i, earnings=cause == "earnings", primary_cause=cause))


def test_weekly_accuracy_and_annotation_queue(engine):
    # 直近 8 週で 20 件、予測帯の的中は 10 件 (50%) → 80% を信頼区間が含まない
    for i in range(20):
        end = TODAY - timedelta(days=1 + (i * 2))
        _scored(engine, 100 + i, end, hit80=i % 2 == 0, cause=None if i % 2 == 0 else "earnings")
    queued = []
    text = weekly.run_weekly(engine, TODAY, lambda t: True, enqueue=lambda r, why: queued.append((r["report_id"], why)))
    assert "予測帯 P10〜P90 の的中率 50%" in text
    assert "■ 今週の予測帯の外れ: 決算" in text
    assert "富士通 中立 → TOPIX 比 -13.0%（決算）" in text
    # 今週 (11/22〜11/28) に終了日が来た外れ (i=1 → 11/25) だけを入れる
    assert queued == [(101, "band_miss:earnings")]


def test_weekly_lists_version_changes_and_flagged_reports(engine):
    base = {"llm_model": "stock-analysis", "prompt_version": "aaa"}
    for i, prompt in ((1, "aaa"), (2, "bbb")):
        r = {"id": i, "ticker": "6702.T", "created_at": f"2026-11-2{i + 4}T03:00:00", **base, "prompt_version": prompt}
        ingest.record_version_change(engine, r)
    snap = _snap(3, TODAY - timedelta(days=2))
    _seed(engine, [snap])
    with engine.begin() as conn:
        conn.execute(
            insert(report_checks).values(
                report_id=3, checked_at=datetime.now(UTC), stale_input=False, stance_missing=True,
                disclaimer_missing=False, number_mismatch=False, detail="{}", notified=True,
            )
        )
    queued = []
    text = weekly.run_weekly(engine, TODAY, lambda t: True, enqueue=lambda r, why: queued.append((r["report_id"], why)))
    assert "■ 版の変化\n・11/26 #2: prompt_version aaa→bbb" in text
    assert "■ レポートの検査で問題: 1 件" in text
    assert queued == [(3, "check:最後の行の判断を読み取れない")]


def test_daily_source_failure_notifies_once(engine):
    rows = []
    for i in range(1, 11):
        status = {"edinet_ok": i > 3, "tool_calls": {"mcp__brave-search__brave_web_search": 2}, "tool_errors": {}}
        rows.append(_snap(i, TODAY - timedelta(days=i % 5), status=status))
    _seed(engine, rows)
    sent = []
    weekly.run_daily(engine, TODAY, lambda t: sent.append(t) or True)
    assert len(sent) == 1 and "EDINETの取得失敗が直近 7 日で 30%" in sent[0]
    assert "ニュース検索" not in sent[0]
    # 翌日も続いていれば知らせ直さない
    weekly.run_daily(engine, TODAY + timedelta(days=1), lambda t: sent.append(t) or True)
    assert len(sent) == 1
