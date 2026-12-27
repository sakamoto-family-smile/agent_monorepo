"""定額プランの Claude で答える流れ。CLI の代わりに、決めた応答を返す偽物を使う。"""

from __future__ import annotations

import asyncio
import json

import config
import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
from llm_client import GatewayToolTurn
from services.analyst import agent, claude_plan, gateway
from services.analyst.agent import answer_question
from services.analyst.claude_plan import ClaudePlan

from tests.analyst_helpers import HOUSEHOLD, TODAY, batch, calls, says, seed, tx

NOV = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
AGGREGATE = ("aggregate_transactions", NOV)
RECORD = ("record_answer", {"meaning": "sold"})


def _result(text: str = "", stop_reason: str = "end_turn", **extra) -> ResultMessage:
    fields = {"subtype": "success", "is_error": False, **extra}
    return ResultMessage(
        duration_ms=1, duration_api_ms=1, num_turns=1, session_id="s", result=text,
        stop_reason=stop_reason, usage={"input_tokens": 3, "output_tokens": 2}, **fields,
    )  # fmt: skip


class FakeClaude:
    """ClaudeSDKClient の代わり。道具は本物を呼ぶ。例外や ResultMessage を入れるとそのまま出す。"""

    def __init__(self, *turns: GatewayToolTurn | ResultMessage | Exception) -> None:
        self.turns, self.prompts, self.results = list(turns), [], []
        self.options, self.closed = None, False

    def __call__(self, options):
        self.options = options
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def query(self, prompt):
        self.prompts.append(prompt)

    async def receive_response(self):
        handlers = {t.name: t.handler for t in self.options.mcp_servers["household"]}
        while True:
            turn = self.turns.pop(0)
            if isinstance(turn, Exception):
                raise turn
            if isinstance(turn, ResultMessage):
                yield turn
                return
            message = AssistantMessage(content=[TextBlock(turn.text)], model="m", message_id=str(len(self.turns)))
            yield message
            yield message  # CLI は 1 つの応答を中身ごとに分けて送る
            if not turn.tool_calls:
                yield _result(turn.text)
                return
            # CLI と違い同時に呼ぶ。順番に実行されることも確かめる
            found = await asyncio.gather(*(handlers[c.name](json.loads(c.arguments)) for c in turn.tool_calls))
            self.results.append([json.loads(r["content"][0]["text"]) for r in found])


@pytest.fixture
async def session(db_session):
    await seed(db_session, batch("2026-11-01", "2026-11-30"), tx("2026-11-03", "ライフ", -5000))
    return db_session


@pytest.fixture
def ask(session, monkeypatch):
    async def _ask(*turns, history=(), asked=None, on_call=None):
        fake = FakeClaude(*turns)
        monkeypatch.setattr(claude_plan, "ClaudeSDKClient", fake)
        monkeypatch.setattr(claude_plan, "create_sdk_mcp_server", lambda _name, tools: tools)
        llm = ClaudePlan("http://gw", "sk-key", "oauth-token", "household-analyst-claude", on_call)
        answer = await answer_question(
            session, HOUSEHOLD, question="先月の食費は?", history=list(history), llm=llm, today=TODAY, asked=asked
        )
        return answer, fake

    return _ask


async def test_answers_from_the_tool_results(ask):
    events = []
    past = [{"role": "user", "content": "前の質問"}, {"role": "assistant", "content": "前の答え"}]
    answer, fake = await ask(calls(AGGREGATE), says("**5,000円**です。"), history=past, on_call=events.append)
    assert (answer.outcome, answer.text, answer.llm_calls) == ("answered", "5,000円です。", 2)
    assert "2026-11-01〜2026-11-30、支出" in answer.footer
    assert "前の答え" in fake.prompts[0] and fake.prompts[0].endswith("先月の食費は?")
    assert (events[0]["model"], events[0]["resp"].usage.input_tokens) == ("household-analyst-claude", 3)
    assert fake.closed


async def test_wrong_number_is_rewritten_once_then_falls_back(ask):
    answer, fake = await ask(calls(AGGREGATE), says("6,000円です"), says("5,000円です"))
    assert (answer.outcome, answer.text, answer.rejected) == ("answered", "5,000円です", 1)
    assert "6,000円" in fake.prompts[1]
    answer, _ = await ask(calls(AGGREGATE), says("6,000円です"), says("7,000円です"))
    assert answer.outcome == "table"
    assert "7,000" not in answer.text


async def test_clarification_stops_the_conversation(ask):
    question = {"question": "どちらの月ですか?", "choices": ["先月の食費", "今月の食費"]}
    answer, fake = await ask(calls(("ask_clarification", question), AGGREGATE), says("使われない"))
    assert (answer.outcome, answer.choices) == ("clarified", ("先月の食費", "今月の食費"))
    assert answer.tools == ("ask_clarification",)
    assert fake.closed


async def test_tools_are_refused_near_the_limit(ask):
    answer, fake = await ask(*[calls(AGGREGATE)] * 5, says("5,000円です"))
    assert (answer.outcome, answer.llm_calls, len(answer.tools)) == ("answered", 6, 4)
    assert "note" in fake.results[3][0]
    assert "error" in fake.results[4][0]
    answer, _ = await ask(*[calls(AGGREGATE)] * 10)
    assert answer.outcome == "table"


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("質問の本文"),
        _result("API Error: 質問の本文", is_error=True, api_error_status=429),
        _result(subtype="error_max_turns"),
        _result("途中まで", stop_reason="max_tokens"),
    ],
)
async def test_failure_after_a_tool_gives_the_table_and_hides_the_message(ask, caplog, failure):
    answer, _ = await ask(calls(AGGREGATE), failure)
    assert answer.outcome == "table"
    assert "合計 5,000円 (1件)" in answer.text
    assert "本文" not in caplog.text


async def test_time_limit_closes_the_cli_and_waits_for_the_tool(ask, monkeypatch):
    finished = []

    async def slow(*_, **__):
        await asyncio.sleep(0.1)
        finished.append(True)
        return {}, None

    monkeypatch.setattr(agent, "TIME_LIMIT_SEC", 0.05)
    monkeypatch.setattr(claude_plan, "call_tool", slow)
    answer, fake = await ask(calls(AGGREGATE))
    assert (answer.outcome, fake.closed, finished) == ("unavailable", True, [True])


async def test_tool_crash_is_raised_and_not_shown_to_the_llm(ask, monkeypatch):
    async def broken(*_, **__):
        raise ZeroDivisionError("秘密")

    monkeypatch.setattr(claude_plan, "call_tool", broken)
    with pytest.raises(ZeroDivisionError):
        await ask(calls(AGGREGATE), says("5,000円です"))


async def test_answer_is_recorded_only_before_reading_the_data(ask, monkeypatch):
    allowed = []

    async def spy(_ctx, run, name, _arguments, *, can_record):
        allowed.append((name, can_record))
        return {}, None

    monkeypatch.setattr(claude_plan, "call_tool", spy)
    monkeypatch.setattr(agent, "build_system_prompt", lambda *_: "system")
    await ask(calls(RECORD), calls(AGGREGATE), calls(RECORD), says("はい"), asked=object())
    assert allowed == [("record_answer", True), ("aggregate_transactions", True), ("record_answer", False)]


async def test_only_household_tools_and_the_plan_token_are_given(ask, monkeypatch):
    _, fake = await ask(says("はい"))
    o = fake.options
    assert (o.tools, o.setting_sources, o.strict_mcp_config) == ([], [], True)
    assert "mcp__household__aggregate_transactions" in o.allowed_tools
    assert "mcp__household__record_answer" not in o.allowed_tools
    assert "no-session-persistence" in o.extra_args
    assert json.loads(o.settings) == {"modelOverrides": {claude_plan.MODEL: "household-analyst-claude"}}
    assert (o.env["ANTHROPIC_API_KEY"], o.env["CLAUDE_CODE_OAUTH_TOKEN"]) == ("", "oauth-token")
    assert o.env["CLAUDE_CODE_MAX_RETRIES"] == "2"
    headers = o.env["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    assert "x-litellm-api-key: Bearer sk-key" in headers
    assert "x-litellm-enable-message-redaction: true" in headers


def test_backend_is_chosen_by_the_setting(monkeypatch):
    s = config.settings
    for name, value in {
        "analyst_enabled": True, "llm_gateway_url": "http://gw", "llm_gateway_key": "sk-test",
        "analyst_backend": "claude", "claude_code_oauth_token": "",
    }.items():  # fmt: skip
        monkeypatch.setattr(s, name, value)
    assert gateway.is_misconfigured()
    monkeypatch.setattr(s, "claude_code_oauth_token", "oauth-token")
    llm = gateway.get_analyst_llm()
    assert isinstance(llm, ClaudePlan)
    assert "oauth-token" not in repr(llm) and "sk-test" not in repr(llm)
    monkeypatch.setattr(s, "analyst_backend", "gemini")
    assert gateway.get_analyst_llm()._model == "household-analyst"
    monkeypatch.setattr(s, "analyst_backend", "typo")
    assert gateway.is_misconfigured()
