import json
from datetime import UTC, date, datetime

import httpx
from sqlalchemy import insert, select
from test_weekly import TODAY, _snap

from llm_eval import news_cause, weekly
from llm_eval.db import disturbances, outcomes, report_snapshots


def _miss(engine, i, *, cause="unknown", hit=False, detail=None, end=date(2026, 11, 20)):
    snap = _snap(i, date(2026, 10, 20))
    snap["end_date"] = end
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots), [snap])
        conn.execute(
            insert(outcomes).values(
                report_id=i, scored_at=datetime.now(UTC), benchmark="1306.T", end_close=2600.0, ret_abs=-0.13,
                ret_bench=0.01, k=0.44, band_hit_80=hit, band_hit_50=hit, langfuse_posted=True,
            )
        )
        conn.execute(
            insert(disturbances).values(
                report_id=i, primary_cause=cause, detail=json.dumps(detail or {"earnings_dates": []})
            )
        )


def _client(answers):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        answer = answers.get(body["ticker"], answers.get("*"))
        if answer == "error":
            return httpx.Response(504)
        return httpx.Response(200, json=answer)

    return httpx.Client(base_url="http://agent", transport=httpx.MockTransport(handler)), seen


def test_targets_only_unknown_misses_not_yet_checked(engine):
    _miss(engine, 1)
    _miss(engine, 2, cause="earnings")
    _miss(engine, 3, hit=True)
    _miss(engine, 4, detail={"news": {"cause": None}})
    assert [t["report_id"] for t in news_cause.targets(engine, 10)] == [1]


def test_run_records_found_and_not_found_and_retries_failures(engine):
    _miss(engine, 1)
    client, seen = _client({"*": {"cause": "通期予想を下方修正", "category": "earnings",
                                  "sources": ["https://example.com/a"]}})
    assert news_cause.run(engine, client) == {"found": 1, "not_found": 0, "failed": 0}
    assert seen[0] == {"ticker": "6702.T", "company_name": "富士通", "start": "2026-10-19", "end": "2026-11-20",
                       "excess_return": -0.14}
    with engine.connect() as conn:
        d = conn.execute(select(disturbances)).one()
        o = conn.execute(select(outcomes)).one()
    assert d.primary_cause == "news"
    assert json.loads(d.detail)["news"]["cause"] == "通期予想を下方修正"
    assert json.loads(d.detail)["earnings_dates"] == []
    assert o.langfuse_posted is False  # miss_cause を送り直す
    # 2 回目は調べない
    assert news_cause.run(engine, client) == {"found": 0, "not_found": 0, "failed": 0}


def test_not_found_is_remembered_and_errors_are_retried(engine):
    _miss(engine, 1)
    client, _ = _client({"*": "error"})
    assert news_cause.run(engine, client)["failed"] == 1
    assert len(news_cause.targets(engine, 10)) == 1
    client, _ = _client({"*": {"cause": None, "category": None, "sources": []}})
    assert news_cause.run(engine, client)["not_found"] == 1
    assert news_cause.targets(engine, 10) == []
    with engine.connect() as conn:
        assert conn.execute(select(disturbances.c.primary_cause)).scalar_one() == "unknown"


def test_weekly_summary_shows_the_news_cause(engine):
    _miss(engine, 1, end=date(2026, 11, 25))
    client, _ = _client({"*": {"cause": "大型受注を発表", "category": "product", "sources": []}})
    news_cause.run(engine, client)
    text = weekly.run_weekly(engine, TODAY, lambda t: True)
    assert "■ 今週の予測帯の外れ: 個別ニュース 1" in text
    assert "（個別ニュース）: 大型受注を発表" in text
