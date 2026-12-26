"""詳細レポートの評価を早める (PROPOSAL-0020 §4.5): 5 営業日の判断 (A1) と、過去の日付の分析 (D)。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from agents import cutoff_probe, data_collection, orchestrator
from fastapi import FastAPI
from fastapi.testclient import TestClient
from models.stock import AnalysisRequest, OHLCVData
from services import panel_runner
from services.analysis_limiter import reset_analysis_slots

from tests.test_orchestrator_instrumentation import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
)
from tests.test_panel import _run, pipeline  # noqa: F401 - fixture

AS_OF = date(2026, 8, 7)


@pytest.fixture
def as_of_pipeline(pipeline, monkeypatch):  # noqa: F811
    """過去の日付の取得を偽物にする。基準日で区切った株価・書類を返す。"""
    calls = pipeline
    calls["as_of_fetch"] = []
    calls["filings_as_of"] = []

    async def _ohlcv_as_of(ticker, period, as_of):
        calls["as_of_fetch"].append((ticker, period, as_of))
        return [OHLCVData(date="2026-08-07", open=1, high=2, low=1, close=2, volume=10)]

    async def _filings(ticker, as_of=None):
        calls["filings_as_of"].append(as_of)
        return []

    calls["fund"] = 0

    async def _fund(ticker):
        calls["fund"] += 1

    async def _query(prompt, options):
        calls["prompts"].append(prompt)
        calls["options"].append(options)
        yield AssistantMessage(content=[TextBlock(
            text="本文\n短期判断（5営業日）: 弱気 / 確信度: 低\n総合判断: 強気 / 確信度: 中"
        )])
        yield ResultMessage()

    monkeypatch.setattr(orchestrator, "fetch_ohlcv_as_of", _ohlcv_as_of)
    monkeypatch.setattr(orchestrator, "collect_filings", _filings)
    monkeypatch.setattr(orchestrator, "fetch_fundamentals", _fund)
    monkeypatch.setattr(orchestrator, "query", _query)
    return calls


# ---------------------------------------------------------------------------
# A1. 5 営業日の判断
# ---------------------------------------------------------------------------


def _prompt(**kw) -> str:
    return orchestrator._build_analysis_prompt(
        ticker="6702.T", company_name="富士通", ohlcv_summary="o", technical_summary="t",
        fundamental_summary="f", **kw,
    )


def test_short_verdict_is_asked_only_when_enabled():
    assert "短期判断" not in _prompt()
    p = _prompt(short_verdict=True)
    assert "短期判断（5営業日）" in p
    # 最後の行は 21 営業日の総合判断のまま
    assert p.rstrip().endswith(")") and p.rfind("短期判断") < p.rfind("総合判断: 強気 / 確信度: 高")
    assert orchestrator._prompt_version("6702.T") != orchestrator._prompt_version("6702.T", short_verdict=True)


async def test_short_verdict_is_saved_when_enabled(as_of_pipeline, monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "short_verdict_enabled", True)
    await _run(AnalysisRequest(query="6702.T"), None)
    _, _, ev = as_of_pipeline["saved"][0]
    assert (ev.stance, ev.confidence) == ("bullish", "medium")
    assert (ev.stance_5d, ev.confidence_5d) == ("bearish", "low")
    assert ev.as_of is None and ev.run_kind == "user"
    assert "短期判断（5営業日）" in as_of_pipeline["prompts"][0]
    assert ev.prompt_version == orchestrator._prompt_version("6702.T", short_verdict=True)


async def test_short_verdict_is_ignored_when_disabled(as_of_pipeline, monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "short_verdict_enabled", False)
    await _run(AnalysisRequest(query="6702.T"), None)
    _, _, ev = as_of_pipeline["saved"][0]
    assert ev.stance_5d is None
    assert "短期判断" not in as_of_pipeline["prompts"][0]


# ---------------------------------------------------------------------------
# D. 過去の日付の分析 (as_of)
# ---------------------------------------------------------------------------


async def test_as_of_restricts_inputs_and_disables_search(as_of_pipeline, monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "short_verdict_enabled", False)
    ctx = orchestrator.AnalysisContext(run_kind="backfill", as_of=AS_OF, company_name="富士通")
    await _run(AnalysisRequest(query="6702.T"), ctx)
    calls = as_of_pipeline
    assert calls["fetched"] == 0  # 今の株価は取らない
    assert calls["fund"] == 0  # 今の指標 (PER など) も取らない
    assert calls["as_of_fetch"] == [("6702.T", "3mo", AS_OF)]
    assert calls["filings_as_of"] == [AS_OF]
    prompt = calls["prompts"][0]
    assert "2026-08-07" in prompt and "基準日" in prompt
    assert "Brave Search" not in prompt
    options = calls["options"][0]
    assert not any(t.startswith("mcp__brave-search") for t in options.allowed_tools)
    assert "mcp__brave-search" in options.disallowed_tools
    assert options.cwd.endswith("workspace_asof")
    _, _, ev = calls["saved"][0]
    assert ev.run_kind == "backfill" and ev.as_of == "2026-08-07"
    assert ev.input_snapshot_uri is None
    assert ev.prompt_version == orchestrator._prompt_version("6702.T", as_of=True)
    assert ev.prompt_version != orchestrator._prompt_version("6702.T")


async def test_as_of_never_captures_a_snapshot(as_of_pipeline):
    ctx = orchestrator.AnalysisContext(run_kind="backfill", as_of=AS_OF, capture_snapshot=True)
    await _run(AnalysisRequest(query="6702.T"), ctx)
    _, _, ev = as_of_pipeline["saved"][0]
    assert ev.input_snapshot_uri is None


async def test_fetch_ohlcv_as_of_drops_rows_after_the_base_date(monkeypatch):
    idx = pd.to_datetime(["2026-08-05", "2026-08-06", "2026-08-07", "2026-08-10"]).tz_localize("Asia/Tokyo")
    df = pd.DataFrame(
        {"Open": [1, 2, 3, 4], "High": [1, 2, 3, 4], "Low": [1, 2, 3, 4], "Close": [1, 2, 3, 4], "Volume": [5] * 4},
        index=idx,
    )
    seen = {}

    class _Ticker:
        def __init__(self, ticker):
            pass

        def history(self, **kw):
            seen.update(kw)
            return df

    monkeypatch.setattr(data_collection.yf, "Ticker", _Ticker)
    rows = await data_collection.fetch_ohlcv_as_of("6702.T", "3mo", AS_OF)
    assert [r.date for r in rows] == ["2026-08-05", "2026-08-06", "2026-08-07"]
    assert seen["end"] == "2026-08-08"
    assert seen["start"] <= "2026-05-07"


# ---------------------------------------------------------------------------
# 内部 API
# ---------------------------------------------------------------------------

TOKEN = "t0k3n-for-tests"


@pytest.fixture
def api(monkeypatch, tmp_path: Path):
    from routes.internal import router

    import config

    reset_analysis_slots()
    monkeypatch.setattr(config.settings, "internal_api_token", TOKEN, raising=False)
    monkeypatch.setattr(config.settings, "backfill_enabled", True, raising=False)
    monkeypatch.setattr(config.settings, "backfill_min_as_of", "2026-08-01", raising=False)
    monkeypatch.setattr(config.settings, "panel_llm_gateway_key", "sk-panel", raising=False)
    seen: list = []

    async def _runner(request, context):
        seen.append((request.query, context))
        yield {"type": "report_complete", "report_id": 42}

    monkeypatch.setattr(panel_runner, "_default_runner", lambda: _runner)
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app), seen
    reset_analysis_slots()


H = {"Authorization": f"Bearer {TOKEN}"}


def test_backfill_api_runs_one_analysis_as_of(api):
    client, seen = api
    resp = client.post("/internal/backfill", json={"ticker": "6702.T", "as_of": "2026-08-07", "company_name": "富士通"},
                       headers=H)
    assert resp.status_code == 200
    assert resp.json() == {"report_id": 42}
    (query, ctx), = seen
    assert query == "6702.T"
    assert (ctx.run_kind, ctx.as_of, ctx.gateway_key, ctx.company_name) == ("backfill", AS_OF, "sk-panel", "富士通")


@pytest.mark.parametrize("as_of", ["2026-07-31", "2999-01-01"])
def test_backfill_api_rejects_dates_before_the_cutoff_or_in_the_future(api, as_of):
    client, seen = api
    resp = client.post("/internal/backfill", json={"ticker": "6702.T", "as_of": as_of}, headers=H)
    assert resp.status_code == 422
    assert seen == []


def test_backfill_api_returns_502_on_llm_error(api, monkeypatch):
    client, _ = api

    async def _runner(request, context):
        raise orchestrator.AnalysisLLMError("budget exceeded")
        yield

    monkeypatch.setattr(panel_runner, "_default_runner", lambda: _runner)
    resp = client.post("/internal/backfill", json={"ticker": "6702.T", "as_of": "2026-08-07"}, headers=H)
    assert resp.status_code == 502


def test_backfill_api_is_hidden_when_disabled(api, monkeypatch):
    import config

    client, _ = api
    monkeypatch.setattr(config.settings, "backfill_enabled", False)
    assert client.post("/internal/backfill", json={"ticker": "6702.T", "as_of": "2026-08-07"}, headers=H).status_code == 404
    assert client.post("/internal/cutoff-probe", json={"month": "2026-08", "items": []}, headers=H).status_code == 404


# ---------------------------------------------------------------------------
# 締め切りの確認
# ---------------------------------------------------------------------------


def test_probe_prompt_lists_items_and_allows_unknown():
    p = cutoff_probe.build_prompt("2026-08", [("1306.T", "TOPIX 連動 ETF"), ("7203.T", "トヨタ")])
    assert "2026 年 8 月" in p and "1306.T" in p and "トヨタ" in p
    assert "null" in p


def test_probe_answer_is_validated():
    ans = cutoff_probe.parse_answer(
        'x {"returns": {"1306.T": 2.5, "7203.T": null, "9999.T": 1, "8306.T": "abc"}, "event": "  日銀が利上げ "}',
        ["1306.T", "7203.T", "8306.T"],
    )
    assert ans.returns == {"1306.T": 2.5, "7203.T": None, "8306.T": None}
    assert ans.event == "日銀が利上げ"
    broken = cutoff_probe.parse_answer("分かりません", ["1306.T"])
    assert broken.returns == {"1306.T": None} and broken.event is None


def test_probe_api(api, monkeypatch):
    client, _ = api
    asked = {}

    async def _ask(month, items):
        asked["args"] = (month, items)
        return cutoff_probe.ProbeAnswer({"1306.T": 1.0}, None)

    monkeypatch.setattr(cutoff_probe, "ask", _ask)
    resp = client.post(
        "/internal/cutoff-probe", json={"month": "2026-08", "items": [{"ticker": "1306.T", "name": "TOPIX"}]}, headers=H
    )
    assert resp.status_code == 200
    assert resp.json() == {"returns": {"1306.T": 1.0}, "event": None}
    assert asked["args"] == ("2026-08", [("1306.T", "TOPIX")])
    bad = client.post("/internal/cutoff-probe", json={"month": "2026/08", "items": []}, headers=H)
    assert bad.status_code == 422
