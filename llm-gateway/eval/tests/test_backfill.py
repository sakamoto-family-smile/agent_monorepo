"""学習の締め切りより後の期間の、過去の日付の分析 (PROPOSAL-0020 §4.5.1)。"""

import json
from datetime import date

import httpx
import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from llm_eval import backfill
from llm_eval.fast_db import backfill_jobs, backfill_probes
from llm_eval.prices import TOPIX

TODAY = date(2026, 12, 2)
CUTOFF = date(2026, 6, 30)


def _settings(**kw):
    base = {"from_date": date(2026, 8, 1), "max_runs": 0, "model_cutoff": CUTOFF, "top": 4, "controls": 2}
    base.update(kw)
    return backfill.BackfillSettings(**base)


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("BACKFILL_FROM", "2026-08-03")
    monkeypatch.setenv("BACKFILL_MAX", "30")
    s = backfill.BackfillSettings.from_env()
    assert s.from_date == date(2026, 8, 3) and s.max_runs == 30
    assert s.model_cutoff == date(2026, 6, 30) and (s.top, s.controls) == (20, 10)
    monkeypatch.delenv("BACKFILL_FROM")
    assert backfill.BackfillSettings.from_env().from_date is None


def test_earliest_as_of_keeps_one_month_after_the_cutoff():
    assert backfill.earliest_as_of(date(2026, 6, 30)) == date(2026, 8, 1)
    assert backfill.earliest_as_of(date(2026, 6, 1)) == date(2026, 8, 1)
    assert backfill.earliest_as_of(date(2026, 11, 30)) == date(2027, 1, 1)
    with pytest.raises(ValueError, match="2026-08-01"):
        backfill.validate(_settings(from_date=date(2026, 7, 15)))
    with pytest.raises(ValueError, match="BACKFILL_FROM"):
        backfill.validate(_settings(from_date=None))
    backfill.validate(_settings())


def test_plan_weeks_are_week_ends_that_can_already_be_scored():
    weeks = backfill.plan_weeks(date(2026, 8, 1), TODAY)
    assert weeks[0] == date(2026, 8, 7)
    from llm_eval.screening import is_week_end

    assert all(is_week_end(w) for w in weeks)
    # 21 営業日後が今日より前
    from llm_eval.calendar import add_business_days

    assert all(add_business_days(w, 21) < TODAY for w in weeks)
    assert add_business_days(backfill.plan_weeks(date(2026, 8, 1), TODAY)[-1], 26) >= TODAY
    assert date(2026, 9, 18) in weeks  # 9/21・9/22 (休場) の前の金曜


def _universe(n=60):
    idx = pd.bdate_range("2025-06-01", "2026-11-30")
    rng = np.random.default_rng(5)
    tickers = [f"{3000 + i}.T" for i in range(n)]
    close = pd.DataFrame(100 * np.cumprod(1 + rng.normal(0, 0.01, (len(idx), n)), axis=0), index=idx, columns=tickers)
    close[TOPIX] = 2000.0
    volume = pd.DataFrame(1e6, index=idx, columns=close.columns)
    sectors = pd.Series({t: f"業種{i % 6}" for i, t in enumerate(tickers)})
    names = pd.Series({t: f"会社{t[:4]}" for t in tickers})
    return close, volume, sectors, names


def test_pick_takes_the_top_and_random_controls_from_the_rest():
    close, volume, sectors, _ = _universe()
    a = backfill.pick(close, volume, sectors, date(2026, 8, 7), top=4, controls=2)
    b = backfill.pick(close, volume, sectors, date(2026, 8, 7), top=4, controls=2)
    assert a == b  # 種は基準日で決まる
    tops = [p for p in a if not p["control"]]
    ctrls = [p for p in a if p["control"]]
    # 点数の高い順 (同点の並びは pandas の版で変わりうるので、順位ではなく点数で確かめる)
    assert [p["score"] for p in tops] == sorted((p["score"] for p in tops), reverse=True) and len(tops) == 4
    assert len(ctrls) == 2 and all(p["rank"] > len(close.columns) // 10 for p in ctrls)
    assert not {p["ticker"] for p in tops} & {p["ticker"] for p in ctrls}


def test_month_return():
    idx = pd.to_datetime(["2026-07-30", "2026-07-31", "2026-08-03", "2026-08-31", "2026-09-01"])
    s = pd.Series([90.0, 100.0, 101.0, 110.0, 120.0], index=idx)
    assert backfill.month_return(s, "2026-08") == pytest.approx(10.0)
    assert backfill.month_return(s.iloc[:3], "2026-08") is None  # 月末の終値がない


class FakeAgent:
    def __init__(self, probe_answers=None, fail=()):
        self.probe_answers = probe_answers or {}
        self.fail = set(fail)
        self.backfills = []
        self.probes = []

    def client(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if request.url.path == "/internal/cutoff-probe":
                self.probes.append(body)
                returns = self.probe_answers.get(body["month"], {})
                event = returns.pop("event", None) if isinstance(returns, dict) else None
                return httpx.Response(200, json={"returns": {i["ticker"]: returns.get(i["ticker"]) for i in body["items"]},
                                                 "event": event})
            self.backfills.append(body)
            if body["ticker"] in self.fail:
                return httpx.Response(502, json={"detail": "analysis failed"})
            return httpx.Response(200, json={"report_id": len(self.backfills)})

        return httpx.Client(base_url="http://agent", transport=httpx.MockTransport(handler))


def _probe_bars():
    """月末の終値が分かる、プローブ用の銘柄の日足。8 月は +10%、9 月以降は横ばい。"""
    idx = pd.bdate_range("2026-06-01", "2026-11-30")
    vals = np.where(idx < pd.Timestamp("2026-08-01"), 100.0, np.where(idx <= pd.Timestamp("2026-08-31"), 110.0, 110.0))
    return pd.DataFrame({t: vals for t, _ in backfill.PROBE_ITEMS}, index=idx)


def _bars(close, volume):
    probe = _probe_bars()

    def bars(tickers, start, end):
        c = pd.concat([close.drop(columns=[c for c in probe if c in close]), probe.reindex(close.index)], axis=1)
        v = volume.reindex(columns=c.columns).fillna(1e6)
        keep = [t for t in tickers if t in c.columns]
        return c.loc[pd.Timestamp(start) : pd.Timestamp(end), keep], v.loc[pd.Timestamp(start) : pd.Timestamp(end), keep]

    return bars


def test_probe_marks_months_the_model_knows(engine):
    close, volume, *_ = _universe()
    agent = FakeAgent(probe_answers={
        "2026-08": {"1306.T": 9.8, "7203.T": 10.5, "8306.T": None},
        "2026-10": {"1306.T": 3.0, "event": "日銀が利上げ"},  # 数字は外れでも、出来事を挙げた月は使わない
    })
    with agent.client() as client:
        result = backfill.probe_months(engine, client, ["2026-08", "2026-09", "2026-10"], _bars(close, volume))
    assert result == {"2026-08": True, "2026-09": False, "2026-10": True}
    with engine.connect() as conn:
        rows = {r.month: r for r in conn.execute(select(backfill_probes))}
    assert rows["2026-08"].hits == 2 and rows["2026-08"].answered == 2
    assert rows["2026-09"].answered == 0
    # 確かめた月は聞き直さない
    with agent.client() as client:
        assert backfill.probe_months(engine, client, ["2026-08"], _bars(close, volume)) == {"2026-08": True}
    assert len(agent.probes) == 3


def test_run_backfill_plans_probes_and_runs_only_unknown_months(engine):
    close, volume, sectors, names = _universe()
    agent = FakeAgent(probe_answers={"2026-08": {"1306.T": 10.0, "7203.T": 10.0}}, fail={"3001.T"})
    settings = _settings(max_runs=5)
    with agent.client() as client:
        out = backfill.run_backfill(engine, client, settings, TODAY, _bars(close, volume), sectors, names)
    assert out["known_months"] == ["2026-08"]
    assert out["planned"] == len(out["weeks"]) * 6
    assert out["ran"] + out["failed"] == 5
    # 8 月の週はモデルが知っているので流さない
    assert all(not b["as_of"].startswith("2026-08") for b in agent.backfills)
    assert {b["as_of"] for b in agent.backfills} == {out["weeks"][len([w for w in out["weeks"] if w.startswith("2026-08")])]}
    assert all(b["company_name"].startswith("会社") for b in agent.backfills)
    with engine.connect() as conn:
        statuses = [r.status for r in conn.execute(select(backfill_jobs))]
    assert statuses.count("done") == out["ran"]

    # 2 回目: 計画は増えず、続きから流す
    with agent.client() as client:
        again = backfill.run_backfill(engine, client, settings, TODAY, _bars(close, volume), sectors, names)
    assert again["planned"] == 0
    assert len(agent.backfills) == 10


def test_run_backfill_with_max_zero_does_not_call_the_analysis(engine):
    close, volume, sectors, names = _universe()
    agent = FakeAgent()
    with agent.client() as client:
        out = backfill.run_backfill(engine, client, _settings(max_runs=0), TODAY, _bars(close, volume), sectors, names)
    assert out["ran"] == 0 and agent.backfills == []
    assert out["status"]["pending"] == out["planned"] > 0


def test_failed_jobs_give_up_after_three_attempts(engine):
    close, volume, sectors, names = _universe()
    agent = FakeAgent(fail={f"{3000 + i}.T" for i in range(60)})
    for _ in range(3):
        with agent.client() as client:
            backfill.run_backfill(engine, client, _settings(max_runs=1), TODAY, _bars(close, volume), sectors, names)
    with engine.connect() as conn:
        first = conn.execute(select(backfill_jobs).order_by(backfill_jobs.c.as_of, backfill_jobs.c.control,
                                                            backfill_jobs.c.rank)).first()
    assert first.status == "failed" and first.attempts == 3
