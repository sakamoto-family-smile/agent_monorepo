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
