from datetime import date

import httpx
import numpy as np
import pandas as pd
from sqlalchemy import select

from llm_eval import screening
from llm_eval.screen_db import screen_outcomes, screen_runs, screen_stats

TICKERS = [f"{1000 + i}.T" for i in range(40)]


def _run(run_id: int, base_date: str) -> dict:
    return {
        "id": run_id,
        "stage": 1,
        "version": "s1-v1",
        "base_date": base_date,
        "universe_version": "2026-10",
        "scores": [
            {"ticker": t, "score": i / 40, "rank": 40 - i, "selected": i >= 30, "control": False,
             "sector33": "電気機器", "factors": {"momentum_12_1": i / 40, "reversal_1m": -i / 40}}
            for i, t in enumerate(TICKERS)
        ],
    }


def _client(runs: list[dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        since = int(request.url.params["since_id"])
        rest = [r for r in runs if r["id"] > since][:1]
        return httpx.Response(200, json={"runs": rest, "next_since_id": rest[-1]["id"] if rest else since})

    return httpx.Client(base_url="http://agent", transport=httpx.MockTransport(handler))


def _fetch(end_ok: bool = True):
    """点数が高い銘柄ほど上がる値動き。TOPIX は横ばい。"""

    def fetch(tickers, start, end, **kwargs):
        last = end if end_ok else end - pd.Timedelta(days=10)
        idx = pd.bdate_range(start, last)
        t = np.arange(len(idx))
        close = {tk: 100 * (1 + 0.001 * (int(tk[:4]) - 1000) * t / 21) for tk in tickers}
        close["1306.T"] = np.full(len(idx), 2000.0)
        df = pd.DataFrame(close, index=idx)
        return df, df * 0 + 1000

    return fetch


def test_is_week_end_respects_holidays():
    assert screening.is_week_end(date(2026, 11, 27))  # 金曜
    assert not screening.is_week_end(date(2026, 11, 26))
    assert screening.is_week_end(date(2026, 12, 30))  # 12/31〜1/3 は休場、次は翌週


def test_ingest_scores_week_end_runs_only(engine):
    runs = [_run(1, "2026-10-29"), _run(2, "2026-10-30")]  # 木・金
    assert screening.ingest_screens(engine, _client(runs)) == 2
    assert screening.ingest_screens(engine, _client(runs)) == 0
    with engine.connect() as conn:
        status = dict(conn.execute(select(screen_runs.c.run_id, screen_runs.c.status)).all())
        end_date = conn.execute(select(screen_runs.c.end_date).where(screen_runs.c.run_id == 2)).scalar()
    assert status == {1: "skipped", 2: "pending"}
    assert end_date == date(2026, 12, 2)  # 21 営業日後 (11/3・11/23 は祝日)

    assert screening.score_due(engine, date(2026, 12, 1), _fetch()) == {}  # まだ最終日の前
    assert screening.score_due(engine, date(2026, 12, 2), _fetch(end_ok=False)) == {"pending": 1}
    assert screening.score_due(engine, date(2026, 12, 2), _fetch()) == {"scored": 1}
    with engine.connect() as conn:
        n = len(conn.execute(select(screen_outcomes)).all())
        stats = dict(conn.execute(select(screen_stats)).one()._mapping)
    assert n == 40
    assert stats["ic"] > 0.99 and stats["top_bottom"] > 0 and stats["selected_excess"] > 0

    summary = screening.summary(engine)
    assert summary["weeks"] == 1 and summary["ic"]["mean"] > 0.99


# --- 段 2 (PROPOSAL-0020 PR4) ---


def _stage2_run(run_id: int, base_date: str) -> dict:
    """候補 40 (段 1 の上位 30 + 対照 10)。段 2 の点数は値動きとよく合い、段 1 の点数は逆向き。"""
    scores = []
    for i, t in enumerate(TICKERS):
        control = i < 10
        scores.append(
            {"ticker": t, "score": round(i / 10 - 2, 2), "rank": 40 - i, "selected": i >= 35, "control": control,
             "sector33": ["電気機器", "銀行業", "小売業"][i % 3],
             "factors": {"momentum_12_1": i / 40, "stage1_score": 1 - i / 40}}
        )
    return {"id": run_id, "stage": 2, "version": "s2-v1", "base_date": base_date, "universe_version": "2026-10",
            "scores": scores}


def test_stage2_run_is_scored_even_mid_week_and_reports_lift(engine):
    import json as _json

    runs = [_stage2_run(5, "2026-10-29")]  # 木曜でも段 2 は採点する
    assert screening.ingest_screens(engine, _client(runs)) == 1
    with engine.connect() as conn:
        assert conn.execute(select(screen_runs.c.status)).scalar() == "pending"
    assert screening.score_due(engine, date(2026, 12, 1), _fetch()) == {"scored": 1}
    with engine.connect() as conn:
        stats = dict(conn.execute(select(screen_stats)).one()._mapping)
    lift = _json.loads(stats["detail"])["stage2"]
    assert lift["n_top"] == 30 and lift["n_control"] == 10
    assert lift["ic_top"] > 0.99 and lift["ic_control"] > 0.99 and lift["ic_within"] > 0.99
    assert lift["stage1_ic"] < -0.99
    assert lift["picked_excess"] > 0 > lift["stage1_pick_excess"] and lift["lift"] > 0
    assert lift["control_gap"] > 0  # 対照は値動きの小さい側 (i < 10)
    assert "stage1_score" in _json.loads(stats["detail"])["factor_ic"]

    out = screening.summary_by_stage(engine)
    assert set(out) == {"stage2"} and out["stage2"]["stage2"]["lift"]["mean"] > 0


def test_stage2_lift_handles_small_groups():
    from llm_eval.screen_metrics import stage2_lift

    snaps = pd.DataFrame(
        {"score": [1.0, 0.0, -1.0], "selected": [True, False, False], "control": [False, False, True],
         "sector33": ["a", "a", "b"], "stage1_score": [0.1, 0.9, 0.5]},
        index=["x", "y", "z"],
    )
    out = stage2_lift(snaps, pd.Series({"x": 0.05, "y": -0.01, "z": 0.0}))
    assert out["ic_top"] is None and out["ic_within"] is None
    assert out["picked_excess"] > 0 and out["lift"] > 0  # 段 1 の順位だけなら y を選んでいた
    assert stage2_lift(snaps, pd.Series(dtype=float)) == {}
