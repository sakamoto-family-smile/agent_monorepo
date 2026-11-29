import json
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from test_ingest import _client, _report

from llm_eval import ingest, langfuse, main, notify
from llm_eval.db import annotations, drift_checks, report_checks


def test_ingest_records_checks_and_notifies_problems_once(engine):
    text = "P50: 3573\n投資助言ではありません。投資判断は自己責任で。\n総合判断: 中立 / 確信度: 中"
    good = _report(1, created_at="2026-11-27 08:30:00", report_text=text)
    bad = _report(2, created_at="2026-11-27 08:30:00", stance=None, input_status={"base_date": "2026-11-20"})
    ingest.ingest(engine, _client([good, bad], []))
    with engine.connect() as conn:
        rows = {r.report_id: r for r in conn.execute(select(report_checks))}
    assert rows[1].stance_missing is False and rows[1].stale_input is False
    assert rows[2].stance_missing is True and rows[2].stale_input is True

    sent = []
    assert notify.notify_report_problems(engine, lambda t: sent.append(t) or True) == 1
    assert len(sent) == 1 and "#2 6702.T (user)" in sent[0] and "#1" not in sent[0]
    assert notify.notify_report_problems(engine, lambda t: sent.append(t) or True) == 0
    assert len(sent) == 1


def test_problems_are_kept_when_notice_fails(engine):
    ingest.ingest(engine, _client([_report(1, stance=None)], []))
    assert notify.notify_report_problems(engine, lambda t: False) == 0
    sent = []
    assert notify.notify_report_problems(engine, lambda t: sent.append(t) or True) == 1


def test_version_change_is_recorded_per_market(engine):
    r1 = _report(1)
    r2 = _report(2, prompt_version="ffffffffffff")
    us = _report(3, ticker="AAPL", prompt_version="999999999999")
    assert ingest.record_version_change(engine, r1) is False
    assert ingest.record_version_change(engine, us) is False  # 市場が違えば比べない
    assert ingest.record_version_change(engine, r2) is True
    assert ingest.record_version_change(engine, r2) is False
    with engine.connect() as conn:
        rows = conn.execute(select(drift_checks).where(drift_checks.c.check == "version_change")).all()
    assert len(rows) == 1
    assert json.loads(rows[0].detail)["to"]["prompt_version"] == "ffffffffffff"


def test_agent_notifier_posts_text():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"sent": 1})

    client = httpx.Client(base_url="http://agent", transport=httpx.MockTransport(handler))
    assert notify.agent_notifier(client)("x" * 6000) is True
    assert seen[0][0] == "/internal/notify" and len(seen[0][1]["text"]) == notify.MAX_CHARS
    failing = httpx.Client(base_url="http://agent", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert notify.agent_notifier(failing)("x") is False


def test_outage_notified_once_until_recovered(engine):
    now = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    ingest.set_state(engine, "ingest:last_success", (now - timedelta(days=4)).isoformat())
    ingest.set_state(engine, "score:last_success", (now - timedelta(hours=20)).isoformat())
    sent = []
    stale = main.check_outages(engine, now, lambda t: sent.append(t) or True)
    assert len(stale) == 1 and "取り込み" in stale[0] and len(sent) == 1
    assert main.check_outages(engine, now + timedelta(days=1), lambda t: sent.append(t) or True) == []
    # 直ったら次の途絶でまた知らせる
    ingest.set_state(engine, "ingest:last_success", now.isoformat())
    main.check_outages(engine, now, lambda t: True)
    later = now + timedelta(days=5)
    ingest.set_state(engine, "score:last_success", later.isoformat())
    assert len(main.check_outages(engine, later, lambda t: sent.append(t) or True)) == 1


def test_never_succeeded_job_counts_from_watch_start(engine):
    start = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    ingest.set_state(engine, "ingest:last_success", start.isoformat())
    sent = []
    assert main.check_outages(engine, start, lambda t: sent.append(t) or True) == []
    # 採点は 1 度も成功していないが、監視を始めてから 3 日たつまでは知らせない
    assert main.check_outages(engine, start + timedelta(days=2), lambda t: True, {"score": "採点"}) == []
    stale = main.check_outages(engine, start + timedelta(days=3), lambda t: sent.append(t) or True, {"score": "採点"})
    assert len(stale) == 1 and "最後の成功 なし" in stale[0]


def test_disabled_job_is_not_watched(engine):
    now = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    ingest.set_state(engine, "ingest:last_success", now.isoformat())
    main.check_outages(engine, now, lambda t: True, {"ingest": "取り込み"})
    assert main.check_outages(engine, now + timedelta(days=10), lambda t: True, {}) == []


def _langfuse(queues, posted, configs=None):
    configs = [] if configs is None else configs

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        listing = {"/api/public/annotation-queues": queues, "/api/public/score-configs": configs}
        if request.method == "GET" and path in listing:
            return httpx.Response(200, json={"data": listing[path], "meta": {"page": 1, "totalPages": 1}})
        if request.method == "POST" and path == "/api/public/score-configs":
            body = json.loads(request.content)
            configs.append({"id": "c-new", "name": body["name"]})
            return httpx.Response(200, json={"id": "c-new"})
        if request.method == "POST" and path == "/api/public/annotation-queues":
            body = json.loads(request.content)
            if not body["scoreConfigIds"]:
                return httpx.Response(400, json={"message": "Invalid request data"})
            queues.append({"id": "q-new", "name": body["name"], "scoreConfigIds": body["scoreConfigIds"]})
            return httpx.Response(200, json={"id": "q-new", "name": body["name"]})
        posted.append((path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "item"})

    return httpx.Client(base_url="http://lf", transport=httpx.MockTransport(handler))


def test_ensure_queue_finds_or_creates():
    assert langfuse.ensure_queue(_langfuse([{"id": "q1", "name": "review"}], []), "review") == "q1"
    queues, configs = [], []
    assert langfuse.ensure_queue(_langfuse(queues, [], configs), "review") == "q-new"
    assert configs == [{"id": "c-new", "name": "review_cause"}]
    assert queues == [{"id": "q-new", "name": "review", "scoreConfigIds": ["c-new"]}]
    # 評価の項目がすでにあれば作り直さない
    queues = []
    existing = [{"id": "c1", "name": "review_cause"}]
    langfuse.ensure_queue(_langfuse(queues, [], existing), "review")
    assert queues[0]["scoreConfigIds"] == ["c1"] and len(existing) == 1


def test_enqueue_adds_session_once(engine):
    posted = []
    enqueue = langfuse.queue_enqueuer(engine, _langfuse([], posted), "q1")
    report = {"report_id": 7, "trace_id": "c" * 32}
    assert enqueue(report, "band_miss:earnings") is True
    assert enqueue(report, "band_miss:earnings") is False
    assert enqueue({"report_id": 8, "trace_id": None}, "x") is False
    assert posted == [
        ("/api/public/annotation-queues/q1/items", {"objectId": "c" * 32, "objectType": "SESSION", "status": "PENDING"})
    ]
    with engine.connect() as conn:
        assert conn.scalar(select(annotations.c.reason)) == "band_miss:earnings"
