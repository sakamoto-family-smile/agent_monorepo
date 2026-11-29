import json
from datetime import date

import httpx
from sqlalchemy import select

from llm_eval import ingest
from llm_eval.db import report_snapshots


def _report(i, **kw):
    r = {
        "id": i, "ticker": "6702.T", "company_name": "富士通", "created_at": "2026-11-29T03:00:00",
        "report_text": "決算発表を控え…\n総合判断: 中立 / 確信度: 中", "trace_id": "b" * 32,
        "llm_model": "stock-analysis", "stance": "neutral", "confidence": "medium",
        "base_date": "2026-11-27", "base_close": 3577.0, "forecast_horizon_days": 21,
        "forecast_end_date": "2026-12-28", "forecast_bands": {"10": 3300.0, "50": 3573.0, "90": 3850.0},
        "run_kind": "user", "panel_version": None, "prompt_version": "abc123def456",
        "code_version": "a2c2799", "input_status": {"price_rows": 61},
    }
    r.update(kw)
    return r


def test_snapshot_row_keeps_numbers_not_text():
    row = ingest.snapshot_row(_report(1))
    assert row["score_status"] == "pending"
    assert row["end_date"] == date(2026, 12, 28) and row["base_date"] == date(2026, 11, 27)
    assert row["earnings_mentioned"] is True
    assert row["report_length"] > 0 and "report_text" not in row
    assert json.loads(row["bands"])["50"] == 3573.0


def test_snapshot_row_computes_end_date_when_missing():
    row = ingest.snapshot_row(_report(1, forecast_end_date=None))
    assert row["end_date"] == date(2026, 12, 28)


def test_snapshot_row_without_verdict_or_bands_is_unscorable():
    row = ingest.snapshot_row(_report(1, stance=None, forecast_bands=None))
    assert row["score_status"] == "unscorable"
    row = ingest.snapshot_row(_report(1, base_date=None))
    assert row["score_status"] == "unscorable"


def _client(pages, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer t0ken"
        since = int(request.url.params["since_id"])
        seen.append(since)
        reports = [r for r in pages if r["id"] > since][: int(request.url.params["limit"])]
        nxt = reports[-1]["id"] if reports else since
        return httpx.Response(200, json={"reports": reports, "next_since_id": nxt})

    return httpx.Client(
        base_url="http://agent", transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer t0ken"},
    )


def test_ingest_pages_and_resumes(engine, monkeypatch):
    monkeypatch.setattr(ingest, "PAGE_LIMIT", 2)
    pages = [_report(i) for i in (3, 5, 8)]
    seen = []
    assert ingest.ingest(engine, _client(pages, seen)) == 3
    assert seen == [0, 5]
    assert ingest.get_state(engine, ingest.SINCE_KEY) == "8"
    # 続きから読む。新しいものだけ入る
    pages.append(_report(9))
    seen.clear()
    assert ingest.ingest(engine, _client(pages, seen)) == 1
    assert seen == [8]
    with engine.connect() as conn:
        assert sorted(conn.scalars(select(report_snapshots.c.report_id))) == [3, 5, 8, 9]


def test_ingest_skips_known_ids(engine):
    seen = []
    ingest.ingest(engine, _client([_report(1)], seen))
    ingest.set_state(engine, ingest.SINCE_KEY, "0")
    assert ingest.ingest(engine, _client([_report(1)], seen)) == 0
