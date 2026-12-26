"""質問から答えまでの流れ。LLM は決めた応答を返すスタブ。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from llm_client import GatewayError
from services.analyst import agent
from services.analyst.agent import UNAVAILABLE, answer_question, strip_markdown

from tests.analyst_helpers import HOUSEHOLD, TODAY, ScriptedLLM, batch, calls, says, seed, tx

NOV = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
AGGREGATE = ("aggregate_transactions", NOV)


@pytest.fixture
async def session(db_session):
    await seed(db_session, batch("2026-11-01", "2026-11-30"), tx("2026-11-03", "ライフ", -5000))
    return db_session


async def _ask(session, llm, history=()):
    return await answer_question(
        session, HOUSEHOLD, question="先月の食費は?", history=list(history), llm=llm, today=TODAY
    )


async def test_answers_with_the_conditions_it_used(session):
    llm = ScriptedLLM(calls(AGGREGATE), says("**5,000円**です。"))
    answer = await _ask(session, llm, history=[{"role": "user", "content": "前の質問"}])
    assert answer.outcome == "answered"
    assert answer.text == "5,000円です。"
    assert "2026-11-01〜2026-11-30、支出" in answer.footer
    assert "データ: 2026-11-30 まで" in answer.footer
    assert [m["role"] for m in llm.requests[1]] == ["system", "user", "user", "assistant", "tool"]


async def test_wrong_number_is_rewritten_once(session):
    llm = ScriptedLLM(calls(AGGREGATE), says("6,000円です"), says("5,000円です"))
    answer = await _ask(session, llm)
    assert (answer.outcome, answer.text, answer.rejected) == ("answered", "5,000円です", 1)
    assert "6,000円" in llm.requests[2][-1]["content"]


async def test_wrong_number_twice_falls_back_to_the_table(session):
    llm = ScriptedLLM(calls(AGGREGATE), says("6,000円です"), says("7,000円です"))
    answer = await _ask(session, llm)
    assert answer.outcome == "table"
    assert "合計 5,000円 (1件)" in answer.text
    assert "7,000" not in answer.text


async def test_number_without_any_tool_is_not_sent(session):
    answer = await _ask(session, ScriptedLLM(says("1,000円です"), says("1,000円です")))
    assert (answer.outcome, answer.text) == ("unavailable", UNAVAILABLE)


@pytest.mark.parametrize(
    "failure",
    [
        GatewayError("x", status_code=429),
        httpx.ConnectError("x"),
        TimeoutError(),
        says(""),
        says("5,000円で", stop_reason="length"),
    ],
)
async def test_llm_failure_after_a_tool_sends_the_table(session, failure):
    assert (await _ask(session, ScriptedLLM(calls(AGGREGATE), failure))).outcome == "table"


async def test_llm_failure_before_any_tool(session):
    assert (await _ask(session, ScriptedLLM(GatewayError("x")))).text == UNAVAILABLE


async def test_time_limit_stops_a_slow_llm(session, monkeypatch):
    class Slow:
        async def complete_with_tools(self, **_):
            await asyncio.sleep(10)

    monkeypatch.setattr(agent, "TIME_LIMIT_SEC", 0.05)
    assert (await _ask(session, Slow())).outcome == "unavailable"


async def test_stops_after_the_call_limit(session):
    llm = ScriptedLLM(*[calls(AGGREGATE)] * 10)
    answer = await _ask(session, llm)
    assert (answer.outcome, answer.llm_calls) == ("table", agent.MAX_LLM_CALLS)


async def test_tools_are_refused_near_the_limit_so_that_it_can_answer(session):
    llm = ScriptedLLM(*[calls(AGGREGATE)] * 5, says("5,000円です"))
    answer = await _ask(session, llm)
    assert (answer.outcome, answer.llm_calls, len(answer.tools)) == ("answered", 6, 4)
    assert "note" in json.loads(llm.requests[4][-1]["content"])
    assert "error" in json.loads(llm.requests[5][-1]["content"])


async def test_every_tool_call_gets_a_result(session):
    many = calls(("nothing", {}), *[AGGREGATE] * 7)
    llm = ScriptedLLM(many, says("5,000円です"))
    answer = await _ask(session, llm)
    results = [m for m in llm.requests[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [c.id for c in many.tool_calls]
    assert "error" in json.loads(results[0]["content"])
    assert "error" in json.loads(results[-1]["content"])
    assert answer.tools[0] == "unknown"  # LLM が書いた名前は記録に残さない


async def test_clarification_becomes_buttons(session):
    question = {"question": "どちらの月ですか?", "choices": ["先月の食費", "今月の食費"]}
    answer = await _ask(session, ScriptedLLM(calls(("ask_clarification", question))))
    assert (answer.outcome, answer.choices) == ("clarified", ("先月の食費", "今月の食費"))


async def test_no_data_does_not_call_the_llm(db_session):
    llm = ScriptedLLM()
    assert "まだ取り込まれていません" in (await _ask(db_session, llm)).text
    assert llm.requests == []


def test_strip_markdown_keeps_negative_amounts():
    assert strip_markdown("## 結果\n- **食費** `5,000円`\n* 外食\n-300円") == "結果\n・食費 5,000円\n・外食\n-300円"
