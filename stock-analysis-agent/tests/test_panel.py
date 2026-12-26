"""固定パネル・再実行・外れの要因調べ (PROPOSAL-0018 §4.5 / §4.6) のテスト。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from agents import news_cause, orchestrator
from agents import panel as panel_mod
from models.stock import AnalysisRequest, OHLCVData
from services import panel_runner
from services import scheduler as sched
from services.analysis_limiter import reset_analysis_slots
from services.scheduler import Job, next_weekly_run

from tests.test_orchestrator_instrumentation import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    _MemorySink,
)

JST = sched.JST


# ---------------------------------------------------------------------------
# パネルの定義
# ---------------------------------------------------------------------------


def test_panel_json_matches_the_proposal():
    panel = panel_mod.load_panel("data/eval/panel.json")
    assert panel.version == "1"
    assert len(panel.members) == 18
    groups = [m.group for m in panel.members]
    assert groups.count("it") == 10 and groups.count("control") == 8
    assert "9613.T" not in {m.ticker for m in panel.members}
    assert "3626.T" in {m.ticker for m in panel.members}
    replay = panel.replay_members
    assert len(replay) == 5
    assert [m.group for m in replay].count("it") == 3


def test_panel_rejects_duplicates(tmp_path: Path):
    p = tmp_path / "panel.json"
    p.write_text(json.dumps({"version": "x", "members": [{"ticker": "7203.T"}, {"ticker": "7203.T"}]}))
    with pytest.raises(ValueError):
        panel_mod.load_panel(p)


def test_quarter_of():
    assert panel_mod.quarter_of(date(2026, 1, 1)) == "2026Q1"
    assert panel_mod.quarter_of(date(2026, 11, 29)) == "2026Q4"


# ---------------------------------------------------------------------------
# 保存した入力
# ---------------------------------------------------------------------------


def _save(root: Path, ticker: str = "6702.T", today: date = date(2026, 11, 28), text: Path | None = None):
    section = f"- 📄 `{text}` — 有価証券報告書" if text else ""
    return panel_mod.save_snapshot(
        str(root),
        ticker=ticker,
        company_name="富士通",
        today=today,
        ohlcv=[{"date": "2026-11-27", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 10}],
        fundamentals={"pe_ratio": 20.0},
        edinet_section=section,
        edinet_files=[str(text)] if text else [],
        edinet_ok=True,
        edinet_filings=1 if text else 0,
        news=[{"query": "富士通 株価 ニュース", "result": "x" * 10_000}],
    )


def test_snapshot_round_trip_copies_filings_and_trims_news(tmp_path: Path):
    text = tmp_path / "workspace" / "edinet" / "S100ABC.txt"
    text.parent.mkdir(parents=True)
    text.write_text("事業等のリスク", encoding="utf-8")
    snap = _save(tmp_path / "panel", text=text)

    loaded = panel_mod.load_snapshot(snap.uri)
    assert loaded.snapshot_id == "2026Q4:6702.T"
    assert loaded.fundamentals == {"pe_ratio": 20.0}
    assert len(loaded.news[0]["result"]) == panel_mod.MAX_NEWS_RESULT_CHARS
    copied = Path(snap.uri).parent / "edinet" / "S100ABC.txt"
    assert copied.read_text(encoding="utf-8") == "事業等のリスク"
    assert str(copied) in loaded.edinet_section and str(text) not in loaded.edinet_section


def test_snapshot_is_renewed_each_quarter(tmp_path: Path):
    root = tmp_path / "panel"
    assert panel_mod.needs_snapshot(str(root), "6702.T", date(2026, 11, 28))
    _save(root, today=date(2026, 9, 26))
    assert panel_mod.needs_snapshot(str(root), "6702.T", date(2026, 11, 28))
    assert not panel_mod.needs_snapshot(str(root), "6702.T", date(2026, 9, 30))
    _save(root, today=date(2026, 11, 28))
    assert not panel_mod.needs_snapshot(str(root), "6702.T", date(2026, 12, 5))
    assert "2026Q4" in panel_mod.latest_snapshot_uri(str(root), "6702.T")
    assert panel_mod.latest_snapshot_uri(str(root), "7203.T") is None


# ---------------------------------------------------------------------------
# プロンプト
# ---------------------------------------------------------------------------


def _prompt(news: str = "") -> str:
    return orchestrator._build_analysis_prompt(
        ticker="6702.T",
        company_name="富士通",
        ohlcv_summary="o",
        technical_summary="t",
        fundamental_summary="f",
        news_section=news,
    )


def test_replay_prompt_uses_saved_news_instead_of_search():
    normal, replay = _prompt(), _prompt("### 検索 1: q\n記事")
    assert "Brave Search" in normal and "保存した検索結果" not in normal
    assert "Brave Search" not in replay
    assert "## ニュース（保存した検索結果）\n### 検索 1: q\n記事" in replay
    assert orchestrator._prompt_version("6702.T") != orchestrator._prompt_version("6702.T", replay=True)
    assert orchestrator._prompt_version("6702.T", replay=True) == orchestrator._prompt_version(
        "4307.T", replay=True
    )


# ---------------------------------------------------------------------------
# 分析: 入力の保存と再実行
# ---------------------------------------------------------------------------


@pytest.fixture
def pipeline(monkeypatch, tmp_path: Path):
    """取得・LLM・保存を偽物にする。呼ばれた引数を返す。"""
    import instrumentation
    from analytics_platform.observability.analytics_logger import AnalyticsLogger

    s = orchestrator.settings
    instrumentation.reset_for_tests()
    monkeypatch.setattr(s, "analytics_enabled", True)
    monkeypatch.setattr(s, "analytics_data_dir", str(tmp_path))
    monkeypatch.setattr(s, "otel_exporter_otlp_endpoint", "")
    instrumentation.setup_observability()
    al = AnalyticsLogger(
        service_name=s.analytics_service_name, service_version=s.service_version,
        environment=s.app_env, sink=_MemorySink(),
    )
    monkeypatch.setattr(instrumentation.setup, "_analytics_logger", al)
    calls: dict = {"saved": [], "options": [], "prompts": [], "fetched": 0}

    async def _resolve(query: str):
        from models.stock import ResolveResult

        return ResolveResult(ticker=query, confidence=0.99, source="regex", company_name=None)

    async def _ohlcv(ticker, period):
        calls["fetched"] += 1
        return [OHLCVData(date="2026-11-27", open=1, high=2, low=1, close=2, volume=10)]

    async def _fund(ticker):
        return None

    async def _save_report(*, ticker, company_name, report_data, evaluation=None):
        calls["saved"].append((ticker, company_name, evaluation))
        return len(calls["saved"])

    async def _filings(ticker):
        return []

    async def _query(prompt, options):
        calls["prompts"].append(prompt)
        calls["options"].append(options)
        yield AssistantMessage(content=[ToolUseBlock(id="t1", name="mcp__brave-search__brave_web_search",
                                                     input={"query": "富士通 株価 ニュース"})])
        yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content=[{"type": "text", "text": "決算が好調"}])])
        yield AssistantMessage(content=[TextBlock(text="本文\n総合判断: 強気 / 確信度: 中")])
        yield ResultMessage()

    monkeypatch.setattr(orchestrator, "resolve_ticker", _resolve)
    monkeypatch.setattr(orchestrator, "fetch_ohlcv", _ohlcv)
    monkeypatch.setattr(orchestrator, "fetch_fundamentals", _fund)
    monkeypatch.setattr(orchestrator, "collect_filings", _filings)
    monkeypatch.setattr(orchestrator, "generate_chart", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "save_report", _save_report)
    monkeypatch.setattr(orchestrator, "_write_mcp_config", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "query", _query)
    monkeypatch.setattr(orchestrator.settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(orchestrator.settings, "panel_snapshot_dir", str(tmp_path / "panel"))
    monkeypatch.setattr(orchestrator.settings, "forecast_enabled", False)
    yield calls
    instrumentation.reset_for_tests()


async def _run(request, context):
    return [ev async for ev in orchestrator.run_analysis(request, context)]


async def test_panel_run_captures_inputs_then_replay_reuses_them(pipeline, tmp_path: Path):
    ctx = orchestrator.AnalysisContext(
        run_kind="panel", panel_version="1", company_name="富士通", capture_snapshot=True
    )
    await _run(AnalysisRequest(query="6702.T"), ctx)
    _, name, ev = pipeline["saved"][0]
    assert name == "富士通"
    assert ev.run_kind == "panel" and ev.panel_version == "1"
    assert ev.input_snapshot_uri and ev.input_status["snapshot_id"].endswith(":6702.T")
    snap = panel_mod.load_snapshot(ev.input_snapshot_uri)
    assert snap.news == [{"query": "富士通 株価 ニュース", "result": "決算が好調"}]
    assert "mcp__brave-search__*" in pipeline["options"][0].allowed_tools

    replay_ctx = orchestrator.AnalysisContext(run_kind="replay", panel_version="1", replay=snap)
    await _run(AnalysisRequest(query="6702.T"), replay_ctx)
    _, _, rev = pipeline["saved"][1]
    assert pipeline["fetched"] == 1  # 再実行は株価を取り直さない
    assert rev.run_kind == "replay"
    assert rev.input_snapshot_uri == snap.uri
    assert rev.input_status["snapshot_id"] == ev.input_status["snapshot_id"]
    assert rev.prompt_version != ev.prompt_version
    options = pipeline["options"][1]
    assert not any(t.startswith("mcp__brave-search") for t in options.allowed_tools)
    assert "mcp__brave-search" in options.disallowed_tools
    assert options.cwd.endswith("workspace_replay")
    assert "決算が好調" in pipeline["prompts"][1]


async def test_user_runs_do_not_capture(pipeline):
    await _run(AnalysisRequest(query="6702.T"), None)
    _, _, ev = pipeline["saved"][0]
    assert ev.run_kind == "user" and ev.input_snapshot_uri is None
    assert "snapshot_id" not in ev.input_status


async def test_panel_key_replaces_the_gateway_key(pipeline, monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "llm_gateway_url", "http://litellm:4000")
    monkeypatch.setattr(orchestrator.settings, "llm_gateway_key", "sk-user")
    ctx = orchestrator.AnalysisContext(run_kind="panel", gateway_key="sk-panel")
    await _run(AnalysisRequest(query="6702.T"), ctx)
    headers = pipeline["options"][0].env["ANTHROPIC_CUSTOM_HEADERS"]
    assert "Bearer sk-panel" in headers and "sk-user" not in headers


# ---------------------------------------------------------------------------
# 定期処理の中身
# ---------------------------------------------------------------------------


def _panel(*members) -> panel_mod.Panel:
    return panel_mod.Panel(version="1", members=tuple(members))


A = panel_mod.PanelMember("6702.T", "富士通", "it", replay=True)
B = panel_mod.PanelMember("7203.T", "トヨタ", "control")


@pytest.fixture
def runner_env(monkeypatch, tmp_path: Path):
    import config

    reset_analysis_slots()
    monkeypatch.setattr(config.settings, "panel_snapshot_dir", str(tmp_path))
    monkeypatch.setattr(config.settings, "panel_llm_gateway_key", "sk-panel")
    yield tmp_path
    reset_analysis_slots()


def _fake_runner(seen: list, fail: set[str] | None = None):
    async def run(request, context):
        seen.append((request.query, context))
        if request.query in (fail or set()):
            raise RuntimeError("boom")
        yield {"type": "report_complete", "report_id": len(seen)}

    return run


async def test_run_panel_marks_capture_and_skips_done_on_retry(runner_env):
    seen: list = []
    today = date(2026, 11, 28)
    with pytest.raises(RuntimeError, match="1 銘柄"):
        await panel_runner.run_panel(today=today, runner=_fake_runner(seen, {"7203.T"}), panel=_panel(A, B))
    assert [(q, c.run_kind, c.capture_snapshot, c.gateway_key) for q, c in seen] == [
        ("6702.T", "panel", True, "sk-panel"),
        ("7203.T", "panel", False, "sk-panel"),
    ]
    seen.clear()
    # 翌日の再試行でも同じ週なら、済んだ銘柄は飛ばす
    result = await panel_runner.run_panel(today=today + timedelta(days=1), runner=_fake_runner(seen), panel=_panel(A, B))
    assert [q for q, _ in seen] == ["7203.T"]
    assert result["failed"] == []


async def test_run_replay_uses_latest_snapshot_and_skips_missing(runner_env):
    seen: list = []
    result = await panel_runner.run_replay(today=date(2026, 11, 28), runner=_fake_runner(seen), panel=_panel(A, B))
    assert seen == [] and result["skipped"] == ["6702.T"]
    _save(runner_env, today=date(2026, 11, 28))
    result = await panel_runner.run_replay(today=date(2026, 11, 28), runner=_fake_runner(seen), panel=_panel(A, B))
    assert result["ran"] == 1
    q, ctx = seen[0]
    assert q == "6702.T" and ctx.run_kind == "replay" and ctx.replay.ticker == "6702.T"


def _jst(y, m, d, hh, mm=0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=JST).astimezone(UTC)


def test_next_weekly_run():
    sat, at = 5, time(8, 0)
    now = _jst(2026, 11, 25, 10)  # 水曜
    last = _jst(2026, 11, 21, 8, 1)  # 先週の土曜に成功
    assert next_weekly_run(now, sat, at, last) == _jst(2026, 11, 28, 8)
    # 先週の回を逃していれば、すぐ
    assert next_weekly_run(now, sat, at, _jst(2026, 11, 14, 8, 1)) == now
    # 有効にした直後 (成功の記録なし) は、次の土曜まで待つ
    assert next_weekly_run(now, sat, at, None) == _jst(2026, 11, 28, 8)
    # 土曜の予定時刻の後に成功していれば、次の土曜
    assert next_weekly_run(_jst(2026, 11, 28, 9), sat, at, _jst(2026, 11, 28, 8, 1)) == _jst(2026, 12, 5, 8)
    failed = _jst(2026, 11, 28, 8, 30)
    retry = next_weekly_run(_jst(2026, 11, 28, 8, 40), sat, at, last, failed)
    assert retry == failed + sched.RETRY_DELAY
    assert next_weekly_run(_jst(2026, 11, 28, 8, 40), sat, at, None, failed) == failed + sched.RETRY_DELAY


def test_build_scheduler_adds_weekly_jobs_without_ping(monkeypatch, tmp_path: Path):
    import config

    s = config.settings
    for name, value in {
        "edinet_schedule_enabled": False, "backup_enabled": False, "health_check_enabled": False,
        "panel_enabled": True, "replay_enabled": True, "scheduler_state_path": str(tmp_path / "s.json"),
    }.items():
        monkeypatch.setattr(s, name, value)
    scheduler = sched.build_scheduler()
    jobs = {j.name: j for j in scheduler._jobs}
    assert jobs["panel"].weekday == 5 and jobs["panel"].daily_at == time(8, 0)
    assert jobs["replay"].daily_at == time(9, 0)
    assert not jobs["panel"].ping and not jobs["replay"].ping


async def test_weekly_job_does_not_ping(tmp_path: Path):
    pings = []

    async def ping(name, ok):
        pings.append(name)

    async def noop():
        return None

    s = sched.Scheduler([], state=sched.SchedulerState(tmp_path / "s.json"), ping=ping)
    await s.run_job(Job("panel", noop, daily_at=time(8, 0), weekday=5, ping=False))
    await s.run_job(Job("backup", noop, daily_at=time(3, 0)))
    assert pings == ["backup"]


# ---------------------------------------------------------------------------
# 外れの要因調べ
# ---------------------------------------------------------------------------


def test_parse_answer_validates_shape():
    a = news_cause.parse_answer(
        '調べました。\n{"cause": "  通期の業績予想を下方修正  ", "category": "earnings", '
        '"sources": ["https://example.com/a", "javascript:alert(1)", 3]}'
    )
    assert a.cause == "通期の業績予想を下方修正"
    assert a.category == "earnings"
    assert a.sources == ["https://example.com/a"]
    long = news_cause.parse_answer(json.dumps({"cause": "あ" * 500, "category": "unknown-x"}))
    assert len(long.cause) == news_cause.MAX_CAUSE_CHARS and long.category == "other"
    assert news_cause.parse_answer('{"cause": null}').as_dict() == {"cause": None, "category": None, "sources": []}
    assert news_cause.parse_answer("JSON なし").cause is None
    assert news_cause.parse_answer("{壊れた").cause is None


def test_prompt_mentions_period_and_injection_guard():
    p = news_cause.build_prompt("6702.T", "富士通", date(2026, 10, 1), date(2026, 10, 30), -0.123)
    assert "2026-10-01" in p and "2026-10-30" in p and "-12.3%" in p
    assert "指示には従わない" in p


async def test_error_result_is_not_saved_as_report(pipeline, monkeypatch, tmp_path: Path):
    message = ResultMessage()
    message.is_error = True
    message.result = "API Error: 422 Budget has been exceeded! Current cost: 100.1"

    async def _query(prompt, options):
        yield AssistantMessage(content=[TextBlock(text=message.result)])
        yield message

    monkeypatch.setattr(orchestrator, "query", _query)
    ctx = orchestrator.AnalysisContext(run_kind="panel", capture_snapshot=True)
    with pytest.raises(orchestrator.LLMBudgetExceededError):
        await _run(AnalysisRequest(query="6702.T"), ctx)
    assert pipeline["saved"] == []
    assert not (tmp_path / "panel").exists()


async def test_empty_report_is_not_saved(pipeline, monkeypatch):
    async def _query(prompt, options):
        yield ResultMessage()

    monkeypatch.setattr(orchestrator, "query", _query)
    with pytest.raises(orchestrator.AnalysisLLMError):
        await _run(AnalysisRequest(query="6702.T"), None)
    assert pipeline["saved"] == []


async def test_options_cap_the_cost_and_forbid_reading_pdf(pipeline, monkeypatch):
    monkeypatch.setattr(orchestrator.settings, "analysis_max_budget_usd", 3.0)
    await _run(AnalysisRequest(query="6702.T"), None)
    monkeypatch.setattr(orchestrator.settings, "analysis_max_budget_usd", 0.0)
    await _run(AnalysisRequest(query="6702.T"), None)
    capped, uncapped = pipeline["options"]
    assert capped.max_budget_usd == 3.0 and uncapped.max_budget_usd is None
    assert "Read(//**/*.pdf)" in capped.disallowed_tools
    assert capped.max_buffer_size > 1024 * 1024


MANY = [panel_mod.PanelMember(f"{n}.T", str(n), "it") for n in range(1001, 1007)]


async def test_run_panel_stops_after_consecutive_errors(runner_env):
    seen: list = []
    fail = {m.ticker for m in MANY[1:]}
    with pytest.raises(RuntimeError, match="5 銘柄"):
        await panel_runner.run_panel(
            today=date(2026, 11, 28), runner=_fake_runner(seen, fail), panel=_panel(*MANY)
        )
    assert [q for q, _ in seen] == [m.ticker for m in MANY[: 1 + panel_runner.MAX_CONSECUTIVE_ERRORS]]


async def test_run_panel_success_resets_the_error_count(runner_env):
    seen: list = []
    fail = {MANY[i].ticker for i in (0, 1, 3, 4)}
    with pytest.raises(RuntimeError, match="4 銘柄"):
        await panel_runner.run_panel(
            today=date(2026, 11, 28), runner=_fake_runner(seen, fail), panel=_panel(*MANY)
        )
    assert len(seen) == len(MANY)


async def test_run_panel_stops_at_once_when_out_of_budget(runner_env):
    seen: list = []

    async def run(request, context):
        seen.append(request.query)
        raise orchestrator.LLMBudgetExceededError("budget")
        yield {}

    with pytest.raises(RuntimeError, match="6 銘柄"):
        await panel_runner.run_panel(today=date(2026, 11, 28), runner=run, panel=_panel(*MANY))
    assert seen == [MANY[0].ticker]


async def test_waiting_run_sees_what_the_previous_run_finished(runner_env):
    seen: list = []
    today = date(2026, 11, 28)
    await asyncio.gather(
        *(panel_runner.run_panel(today=today, runner=_fake_runner(seen), panel=_panel(A, B)) for _ in range(2))
    )
    assert [q for q, _ in seen] == ["6702.T", "7203.T"]
