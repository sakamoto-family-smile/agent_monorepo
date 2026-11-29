"""分析結果から採点用の値を取り出す (PROPOSAL-0014)。"""

from __future__ import annotations

from agents import orchestrator
from agents.forecast import ForecastResult


def _forecast() -> ForecastResult:
    return ForecastResult(
        horizon_days=2,
        percentiles=(10, 50, 90),
        bands={10: (95.0, 90.0), 50: (100.0, 101.0), 90: (105.0, 112.0)},
        dates=("2026-11-24", "2026-11-25"),
        last_price=100.0,
        last_date="2026-11-21",
    )


def test_takes_final_day_bands_and_verdict():
    ev = orchestrator._build_evaluation("本文\n総合判断: 弱気 / 確信度: 高", _forecast(), "t" * 32)
    assert (ev.stance, ev.confidence, ev.trace_id) == ("bearish", "high", "t" * 32)
    assert (ev.base_date, ev.base_close) == ("2026-11-21", 100.0)
    assert (ev.forecast_horizon_days, ev.forecast_end_date) == (2, "2026-11-25")
    assert ev.forecast_bands == {10: 90.0, 50: 101.0, 90: 112.0}


def test_without_forecast_or_verdict_keeps_trace_only():
    ev = orchestrator._build_evaluation("総合評価は強気", None, "t" * 32)
    assert ev.trace_id == "t" * 32
    assert ev.stance is None and ev.forecast_bands is None and ev.base_close is None


def test_prompt_version_ignores_data_but_differs_by_market():
    v1 = orchestrator._prompt_version("7203.T")
    assert v1 == orchestrator._prompt_version("6758.T")
    assert len(v1) == 12
    assert v1 != orchestrator._prompt_version("AAPL")


def test_evaluation_carries_versions_and_input_status():
    status = {"base_date": "2026-11-21", "tool_calls": {}}
    ev = orchestrator._build_evaluation(
        "総合判断: 中立 / 確信度: 低", _forecast(), "t" * 32, ticker="7203.T", input_status=status
    )
    assert ev.run_kind == "user"
    assert ev.prompt_version == orchestrator._prompt_version("7203.T")
    assert ev.code_version == orchestrator.settings.code_version
    assert ev.input_status == status


def test_input_status_summarizes_sources():
    from models.stock import OHLCVData

    rows = [OHLCVData(date="2026-11-21", open=1, high=1, low=1, close=1, volume=1)]
    status = orchestrator._build_input_status(
        rows, None, edinet_ok=False, edinet_filings=0, tool_calls={"b": 1, "a": 2}
    )
    assert status == {
        "base_date": "2026-11-21",
        "price_rows": 1,
        "fundamentals": False,
        "edinet_ok": False,
        "edinet_filings": 0,
        "tool_calls": {"a": 2, "b": 1},
        "tool_errors": {},
    }


def test_input_status_records_tool_errors_and_run_stats():
    stats = orchestrator._run_stats(
        type("ResultMessage", (), {"duration_ms": 61000, "num_turns": 7, "total_cost_usd": 0.42,
                                   "usage": {"output_tokens": 3200}})()
    )
    status = orchestrator._build_input_status(
        [], None, edinet_ok=True, edinet_filings=2, tool_calls={"mcp__brave-search__web": 3},
        tool_errors={"mcp__brave-search__web": 1}, run_stats=stats,
    )
    assert status["tool_errors"] == {"mcp__brave-search__web": 1}
    assert status["duration_ms"] == 61000
    assert status["num_turns"] == 7
    assert status["cost_usd"] == 0.42
    assert status["output_tokens"] == 3200
