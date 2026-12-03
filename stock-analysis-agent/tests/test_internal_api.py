"""評価サービス向けの内部 API (PROPOSAL-0018)。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

TOKEN = "t0k3n-for-tests"


@pytest.fixture
async def db(tmp_path: Path, monkeypatch):
    import config
    from services import database
    from services.db_engine import dispose_engine

    await dispose_engine()
    monkeypatch.setattr(config.settings, "database_url", "", raising=False)
    monkeypatch.setattr(config.settings, "db_host", "", raising=False)
    monkeypatch.setattr(config.settings, "db_path", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(config.settings, "db_auto_create", True, raising=False)
    await database.init_db()
    yield database
    await dispose_engine()


def _client(monkeypatch, token: str = TOKEN) -> TestClient:
    import config
    from routes.internal import router

    monkeypatch.setattr(config.settings, "internal_api_token", token, raising=False)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


async def _seed(db) -> list[int]:
    ev = db.ReportEvaluation(
        trace_id="a" * 32,
        stance="bullish",
        confidence="medium",
        base_date="2026-11-20",
        base_close=3312.0,
        forecast_horizon_days=21,
        forecast_end_date="2026-12-21",
        forecast_bands={10: 3000.0, 90: 3600.0},
        prompt_version="abcdef123456",
        code_version="1234567",
        input_status={"base_date": "2026-11-20", "tool_calls": {"x": 1}},
        stance_5d="bearish",
        confidence_5d="low",
    )
    ids = [await db.save_report("7203.T", "トヨタ", {"report_text": f"本文{i}"}, evaluation=ev) for i in range(3)]
    return ids


async def test_lists_reports_after_cursor_with_parsed_fields(db, monkeypatch):
    ids = await _seed(db)
    client = _client(monkeypatch)
    headers = {"Authorization": f"Bearer {TOKEN}"}

    first = client.get("/internal/reports", params={"limit": 2}, headers=headers).json()
    assert [r["id"] for r in first["reports"]] == ids[:2]
    assert first["next_since_id"] == ids[1]
    r = first["reports"][0]
    assert r["report_text"] == "本文0"
    assert r["forecast_bands"] == {"10": 3000.0, "90": 3600.0}
    assert r["input_status"] == {"base_date": "2026-11-20", "tool_calls": {"x": 1}}
    assert (r["run_kind"], r["prompt_version"], r["code_version"]) == ("user", "abcdef123456", "1234567")
    assert (r["stance_5d"], r["confidence_5d"], r["as_of"]) == ("bearish", "low", None)

    rest = client.get("/internal/reports", params={"since_id": first["next_since_id"]}, headers=headers).json()
    assert [r["id"] for r in rest["reports"]] == ids[2:]
    empty = client.get("/internal/reports", params={"since_id": ids[2]}, headers=headers).json()
    assert empty == {"reports": [], "next_since_id": ids[2]}


@pytest.mark.parametrize("header", [None, "Bearer wrong", f"Basic {TOKEN}", TOKEN])
async def test_rejects_missing_or_wrong_token(db, monkeypatch, header):
    client = _client(monkeypatch)
    headers = {"Authorization": header} if header else {}
    assert client.get("/internal/reports", headers=headers).status_code == 401


async def test_hidden_when_token_is_not_configured(db, monkeypatch):
    client = _client(monkeypatch, token="")
    assert client.get("/internal/reports", headers={"Authorization": "Bearer "}).status_code == 404


async def test_limit_is_capped(db, monkeypatch):
    client = _client(monkeypatch)
    resp = client.get("/internal/reports", params={"limit": 1000}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 422


def test_main_app_does_not_mount_internal_api_without_token():
    import config
    import main

    assert not config.settings.internal_api_token
    assert not any(getattr(r, "path", "").startswith("/internal") for r in main.app.routes)


class _PushStub:
    def __init__(self) -> None:
        self.pushed: list[dict] = []

    async def push_text(self, *, to: str, text: str) -> None:
        self.pushed.append({"to": to, "text": text})


def test_notify_pushes_to_health_notify_users(monkeypatch):
    import config
    from services.line_client import set_line_bot_client

    stub = _PushStub()
    set_line_bot_client(stub)
    monkeypatch.setattr(config.settings, "health_notify_user_ids", "Uadmin1,Uadmin2", raising=False)
    try:
        client = _client(monkeypatch)
        r = client.post(
            "/internal/notify", json={"text": "週次まとめ"}, headers={"Authorization": f"Bearer {TOKEN}"}
        )
    finally:
        set_line_bot_client(None)
    assert r.status_code == 200
    assert r.json() == {"sent": 2}
    assert [(p["to"], p["text"]) for p in stub.pushed] == [("Uadmin1", "週次まとめ"), ("Uadmin2", "週次まとめ")]


def test_notify_requires_token_and_text(monkeypatch):
    client = _client(monkeypatch)
    assert client.post("/internal/notify", json={"text": "x"}).status_code == 401
    r = client.post("/internal/notify", json={"text": ""}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 422


def test_notify_without_recipients_sends_nothing(monkeypatch):
    import config

    monkeypatch.setattr(config.settings, "health_notify_user_ids", "", raising=False)
    client = _client(monkeypatch)
    r = client.post("/internal/notify", json={"text": "x"}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.json() == {"sent": 0}


_CAUSE_BODY = {"ticker": "6702.T", "company_name": "富士通", "start": "2026-10-01", "end": "2026-10-30",
               "excess_return": -0.12}


def test_news_cause_is_hidden_without_model(monkeypatch):
    import config

    monkeypatch.setattr(config.settings, "news_cause_model", "", raising=False)
    client = _client(monkeypatch)
    resp = client.post("/internal/news-cause", json=_CAUSE_BODY, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 404


def test_news_cause_returns_the_checked_answer(monkeypatch):
    import config
    from agents import news_cause

    seen = {}

    async def fake(ticker, name, start, end, excess):
        seen.update(ticker=ticker, name=name, start=start, end=end, excess=excess)
        return news_cause.NewsCause("業績予想を下方修正", "earnings", ["https://example.com/a"])

    monkeypatch.setattr(config.settings, "news_cause_model", "claude-haiku-5-5", raising=False)
    monkeypatch.setattr(news_cause, "explain_miss", fake)
    client = _client(monkeypatch)
    assert client.post("/internal/news-cause", json=_CAUSE_BODY).status_code == 401
    resp = client.post("/internal/news-cause", json=_CAUSE_BODY, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 200
    assert resp.json() == {"cause": "業績予想を下方修正", "category": "earnings", "sources": ["https://example.com/a"]}
    assert seen["name"] == "富士通" and str(seen["start"]) == "2026-10-01" and seen["excess"] == -0.12
    bad = {**_CAUSE_BODY, "ticker": "6702.T; rm -rf"}
    assert client.post("/internal/news-cause", json=bad, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 422
    rev = {**_CAUSE_BODY, "start": "2026-11-01"}
    assert client.post("/internal/news-cause", json=rev, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 422
