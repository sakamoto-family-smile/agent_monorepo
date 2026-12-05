"""多段の絞り込みの段 3 と段ごとの上乗せ (PROPOSAL-0020 PR5): 段 3 の採点・B3・逐次検定 (C1)・負けていないことの確認 (C2)。"""

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select
from test_screening import TICKERS, _client, _run, _stage2_run

from llm_eval import funnel, screening, seqtest
from llm_eval.screen_db import screen_run_info, screen_stats

# ---------------------------------------------------------------------------
# C1: 常に有効な信頼区間
# ---------------------------------------------------------------------------


def test_confidence_sequence_is_wider_than_fixed_interval_and_centered():
    rng = np.random.default_rng(0)
    x = rng.normal(0.01, 0.02, 30)
    cs = seqtest.confidence_sequence(x, lags=0)
    fixed = 1.96 * x.std() / np.sqrt(len(x))
    lo, hi = cs["cs"]
    assert cs["n"] == 30 and lo < cs["mean"] < hi
    assert (hi - lo) / 2 > fixed


def test_confidence_sequence_decides_early_on_a_large_effect():
    x = np.full(20, 0.03) + np.random.default_rng(1).normal(0, 0.01, 20)
    assert seqtest.confidence_sequence(x, lags=0)["decided"] == "positive"
    assert seqtest.confidence_sequence(-x, lags=0)["decided"] == "negative"


def test_confidence_sequence_keeps_false_alarms_low_when_peeking_every_week():
    """効きのない系列を毎週のぞいても、どこかで「差がある」と出る割合が 5% 前後に収まる。"""
    rng = np.random.default_rng(2)
    alarms = 0
    for _ in range(300):
        x = rng.normal(0, 0.02, 52)
        if any(seqtest.confidence_sequence(x[:t], lags=0)["decided"] for t in range(5, 53)):
            alarms += 1
    assert alarms / 300 < 0.1


def test_confidence_sequence_handles_short_series():
    assert seqtest.confidence_sequence([0.01])["cs"] == [None, None]
    assert seqtest.confidence_sequence([None, float("nan")])["n"] == 0


# ---------------------------------------------------------------------------
# C2: 負けていないことの確認
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cs", "expected"),
    [
        ([0.001, 0.02], "better"),
        ([-0.004, 0.01], "not_worse"),
        ([-0.02, 0.01], "undecided"),
        ([-0.03, -0.006], "worse"),
        ([None, None], "undecided"),
    ],
)
def test_noninferiority_verdicts(cs, expected):
    assert seqtest.noninferiority({"cs": cs}, margin=0.005) == expected


# ---------------------------------------------------------------------------
# 段 3 の採点
# ---------------------------------------------------------------------------


def _fetch_centered(center: int = 1034):
    """コードが ``center`` より大きい銘柄ほど上がり、小さい銘柄ほど下がる値動き。TOPIX は横ばい。"""

    def fetch(tickers, start, end, **kwargs):
        idx = pd.bdate_range(start, end)
        t = np.arange(len(idx))
        close = {tk: 100 * (1 + 0.001 * (int(tk[:4]) - center) * t / 21) for tk in tickers}
        close["1306.T"] = np.full(len(idx), 2000.0)
        df = pd.DataFrame(close, index=idx)
        return df, df * 0 + 1000

    return fetch


def _stage3_run(run_id: int, base_date: str) -> dict:
    """15 銘柄 (上位 10 + 対照 5)。値動きはコードが大きいほど良い。判断・B3 は値動きとよく合う。"""
    picks = TICKERS[25:]  # 1025〜1039
    scores = []
    for i, t in enumerate(picks):
        control = i < 5
        stance = 1.0 if i >= 10 else (0.0 if i >= 5 else -0.6)
        scores.append(
            {"ticker": t, "score": stance, "rank": 15 - i, "selected": not control, "control": control,
             "sector33": "電気機器",
             "factors": {"stage2_score": 1 - i / 15, "b3_score": i / 14, "report_id": 100 + i}}
        )
    return {"id": run_id, "stage": 3, "version": "s3-v1", "base_date": base_date, "universe_version": "2026-10",
            "created_at": f"{base_date[:8]}{int(base_date[8:]) + 1:02d} 01:30:00", "scores": scores}


def test_stage3_run_is_scored_with_b3_and_lift(engine):
    runs = [_stage3_run(7, "2026-10-29")]
    assert screening.ingest_screens(engine, _client(runs)) == 1
    with engine.connect() as conn:
        info = conn.execute(select(screen_run_info)).one()
    assert info.created_at == "2026-10-30 01:30:00"
    assert screening.score_due(engine, date(2026, 12, 1), _fetch_centered()) == {"scored": 1}
    with engine.connect() as conn:
        stats = dict(conn.execute(select(screen_stats)).one()._mapping)
    detail = json.loads(stats["detail"])
    s3 = detail["stage3"]
    assert s3["n_top"] == 10 and s3["n_control"] == 5
    assert s3["b3_ic"] > 0.99 and s3["stage2_ic"] < -0.99 and s3["ic_all"] > 0.5
    # 上位 10 のうち強気 (後ろ 5 銘柄) だけを買うので、上位 10 をそのまま買うより良い
    assert s3["picked_excess"] > 0 and s3["lift"] > 0 and s3["control_gap"] > 0 and s3["stance_gap"] > 0
    assert "report_id" not in detail["factor_ic"] and "b3_score" in detail["factor_ic"]
    out = screening.summary_by_stage(engine)
    assert out["stage3"]["stage3"]["lift"]["mean"] > 0


def test_stage3_lift_without_b3_or_controls():
    from llm_eval.screen_metrics import stage3_lift

    snaps = pd.DataFrame(
        {"score": [1.0, 0.0, -1.0], "selected": [True, True, True], "control": [False, False, False],
         "stage2_score": [0.1, 0.9, 0.5]},
        index=["x", "y", "z"],
    )
    out = stage3_lift(snaps, pd.Series({"x": 0.05, "y": -0.01, "z": 0.0}))
    assert out["b3_ic"] is None and out["control_gap"] is None
    assert out["picked_excess"] == pytest.approx(0.05 / 3) and out["stage2_excess"] == pytest.approx(0.04 / 3)


# ---------------------------------------------------------------------------
# 段ごとの上乗せ (週ごとの系列と、まとめの文)
# ---------------------------------------------------------------------------


def _seed_funnel(engine, weeks=("2026-10-23", "2026-10-30")):
    runs = []
    rid = 1
    for base in weeks:
        runs += [_run(rid, base), _stage2_run(rid + 1, base), _stage3_run(rid + 2, base)]
        rid += 3
    assert screening.ingest_screens(engine, _client(runs)) == len(runs)
    screening.score_due(engine, date(2026, 12, 10), _fetch_centered())


def test_weekly_series_lines_up_stages_by_base_date(engine):
    _seed_funnel(engine)
    df = funnel.weekly_series(engine)
    assert list(df.index) == [date(2026, 10, 23), date(2026, 10, 30)]
    assert df[["s1", "s2", "s3"]].notna().all().all()
    # 段 1 の上位 20 は点数の高い (=値動きの良い) 20 銘柄、段 2 は上位 5、段 3 は強気の 5 銘柄に資金の 1/2
    assert (df["d21"] == df["s2"] - df["s1"]).all() and (df["d32"] == df["s3"] - df["s2"]).all()


def test_summary_and_lines_report_lifts_with_sequential_intervals(engine):
    _seed_funnel(engine)
    out = funnel.summary(engine, margin=0.005)
    assert out["weeks"] == 2
    for key in ("lift_s2_s1", "lift_s3_s2"):
        assert set(out[key]) >= {"n", "mean", "cs", "decided", "noninferiority"}
    text = "\n".join(funnel.lines(out))
    assert "段ごとの上乗せ" in text and "段 3 − 段 2" in text and "0.5%" in text


def test_summary_is_empty_without_scored_runs(engine):
    assert funnel.summary(engine)["weeks"] == 0
    assert funnel.lines(funnel.summary(engine)) == []


def test_weekly_summary_includes_stage_lifts(engine):
    from llm_eval import weekly

    _seed_funnel(engine)
    sent: list[str] = []
    text = weekly.run_weekly(engine, date(2026, 12, 12), lambda t: sent.append(t) or True)
    assert "■ 多段の絞り込み" in text and sent == [text]


def test_weekly_counts_and_source_checks_include_funnel_analyses():
    from llm_eval import weekly

    snaps = [
        {"run_kind": "funnel", "input_status": {"edinet_ok": False}},
        {"run_kind": "funnel_control", "input_status": {"edinet_ok": True}},
        {"run_kind": "replay", "input_status": {"edinet_ok": False}},
    ]
    edinet = next(r for r in weekly.source_failure_checks(snaps) if r.check == "source_failure:edinet")
    assert edinet.n == 2 and edinet.value == 0.5
    text = weekly.build_summary(
        start=date(2026, 12, 6), end=date(2026, 12, 12), week_snaps=snaps, week_scored=[], window_scored=[],
        alerts=[], version_changes=[], problem_count=0,
    )
    assert "段 3 1 件" in text and "段 3 の対照 1 件" in text
