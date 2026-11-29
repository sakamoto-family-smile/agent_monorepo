import json
from datetime import UTC, date, datetime

import httpx
from sqlalchemy import insert, select

from llm_eval import langfuse
from llm_eval.db import disturbances, outcomes, report_snapshots

SNAP = {
    "report_id": 7, "ticker": "6702.T", "trace_id": "c" * 32, "stance": "bullish", "confidence": "high",
    "base_date": date(2026, 6, 1), "base_close": 3000.0, "horizon_days": 21, "end_date": date(2026, 6, 30),
    "run_kind": "user", "score_status": "scored", "score_attempts": 0,
    "ingested_at": datetime.now(UTC),
}
OUT = {
    "report_id": 7, "scored_at": datetime.now(UTC), "benchmark": "1306.T", "end_close": 3300.0,
    "ret_abs": 0.10, "ret_bench": 0.02, "k": 0.43, "band_rel": 0.03, "actual_rel": "bullish",
    "actual_abs": "bullish", "hit_rel": True, "hit_abs": True, "band_hit_80": False, "band_hit_50": False,
    "brier_model": 0.095, "brier_base": 0.66, "crps_model": 0.03, "crps_base": 0.04, "langfuse_posted": False,
}
DIST = {"report_id": 7, "market": False, "sector": False, "earnings": True, "macro": True, "fx": False,
        "corporate_action": False, "primary_cause": "earnings", "detail": "{}"}


def test_score_payloads_are_idempotent_and_session_scoped():
    bodies = langfuse.score_payloads(SNAP, OUT, DIST)
    names = [b["name"] for b in bodies]
    assert names == [
        "direction_topix", "direction_abs", "band_hit_80", "band_hit_50", "brier", "crps", "disturbance", "miss_cause",
    ]
    assert all(b["sessionId"] == "c" * 32 for b in bodies)
    assert bodies[0]["id"] == "llm-eval-7-direction_topix" and bodies[0]["value"] == 1
    assert bodies[0]["dataType"] == "BOOLEAN"
    assert bodies[-2]["value"] == "earnings" and bodies[-1]["value"] == "earnings"


def test_no_miss_cause_when_inside_band():
    dist = {**DIST, "primary_cause": None, "market": True}
    bodies = langfuse.score_payloads(SNAP, {**OUT, "band_hit_80": True}, dist)
    assert [b["value"] for b in bodies if b["name"] == "disturbance"] == ["market+earnings"]
    assert "miss_cause" not in [b["name"] for b in bodies]


def test_post_pending_sends_once(engine):
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots).values(**SNAP))
        conn.execute(insert(outcomes).values(**OUT))
        conn.execute(insert(disturbances).values(**DIST))
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x"})

    client = httpx.Client(base_url="http://lf", transport=httpx.MockTransport(handler))
    assert langfuse.post_pending(engine, client) == 1
    assert len(sent) == 8
    assert langfuse.post_pending(engine, client) == 0
    with engine.connect() as conn:
        assert conn.scalar(select(outcomes.c.langfuse_posted)) is True


def test_post_pending_keeps_row_on_error(engine):
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots).values(**SNAP))
        conn.execute(insert(outcomes).values(**OUT))
        conn.execute(insert(disturbances).values(**DIST))
    client = httpx.Client(base_url="http://lf", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert langfuse.post_pending(engine, client) == 0
    with engine.connect() as conn:
        assert conn.scalar(select(outcomes.c.langfuse_posted)) is False


def test_post_pending_skips_reports_without_trace(engine):
    with engine.begin() as conn:
        conn.execute(insert(report_snapshots).values(**{**SNAP, "trace_id": None}))
        conn.execute(insert(outcomes).values(**OUT))
        conn.execute(insert(disturbances).values(**DIST))
    client = httpx.Client(base_url="http://lf", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert langfuse.post_pending(engine, client) == 0
    with engine.connect() as conn:
        assert conn.scalar(select(outcomes.c.langfuse_posted)) is True
