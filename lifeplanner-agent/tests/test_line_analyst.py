"""LINE の自然文から答えを返すまで (設定・返信・会話の履歴)。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import config
import pytest
from models.db import ConversationMessage
from repositories.conversation import add_exchange, purge_conversations, recent_messages
from services import database, line_analyst, line_reply
from services.analyst import gateway
from services.line_client import LineTextEvent, _text_message, set_line_bot_client
from sqlalchemy import select

from tests.analyst_helpers import HOUSEHOLD, ScriptedLLM, batch, calls, says, seed, tx
from tests.test_line_webhook import StubLineBotClient

AGGREGATE = calls(("aggregate_transactions", {"start_date": "2026-11-01", "end_date": "2026-11-30"}))


@pytest.fixture
async def line(client, monkeypatch):
    monkeypatch.setattr(config.settings, "analyst_enabled", True)
    stub = StubLineBotClient()
    set_line_bot_client(stub)
    async with database.session_scope() as session:
        await seed(session, batch("2026-11-01", "2026-11-30"), tx("2026-11-03", "ライフ", -5000))
    yield stub
    set_line_bot_client(None)
    gateway.set_analyst_llm(None)


async def _send(client, line, text, user_id="U_alice"):
    line.events_to_return = [LineTextEvent("text", user_id, "rt", text)]
    response = await client.post("/api/line/webhook", content=b"{}", headers={"X-Line-Signature": "x"})
    assert response.status_code == 200
    return line.replies[-1]


async def _history():
    async with database.session_scope() as session:
        rows = await session.scalars(select(ConversationMessage).order_by(ConversationMessage.id))
        return [(m.line_user_id, m.role, m.content) for m in rows]


async def test_question_is_answered_and_remembered(client, line):
    llm = ScriptedLLM(AGGREGATE, says("5,000円です"), says("何の内訳ですか"), says("はい"))
    gateway.set_analyst_llm(llm)
    assert "/help" in (await _send(client, line, "こんにちは"))["text"]  # 初回は案内だけ
    reply = await _send(client, line, "先月の食費は?")
    assert reply["type"] == "text"
    assert reply["text"].startswith("5,000円です\n\n調べた条件")
    assert await _history() == [("U_alice", "user", "先月の食費は?"), ("U_alice", "assistant", "5,000円です")]

    await _send(client, line, "内訳は?")
    assert [m["content"] for m in llm.requests[2][1:]] == ["先月の食費は?", "5,000円です", "内訳は?"]

    await _send(client, line, "こんにちは", user_id="U_bob")
    await _send(client, line, "内訳は?", user_id="U_bob")
    assert len(llm.requests[3]) == 2  # ほかの人の会話は混ざらない


async def test_disabled_keeps_the_old_reply(client, line, monkeypatch):
    await _send(client, line, "こんにちは")
    monkeypatch.setattr(config.settings, "analyst_enabled", False)
    assert "認識できない" in (await _send(client, line, "先月の食費は?"))["text"]
    assert "■ 質問" not in (await _send(client, line, "/help"))["text"]


async def test_help_shows_examples_when_enabled(client, line):
    gateway.set_analyst_llm(ScriptedLLM())
    assert "■ 質問" in (await _send(client, line, "/help"))["text"]


async def test_too_long_question_is_not_sent_to_the_llm(client, line):
    gateway.set_analyst_llm(ScriptedLLM())
    await _send(client, line, "こんにちは")
    assert (await _send(client, line, "あ" * 501))["text"] == line_analyst.TOO_LONG


@pytest.mark.parametrize("cause", ["slow", "reply_error"])
async def test_push_is_used_when_reply_is_impossible(client, line, monkeypatch, cause):
    gateway.set_analyst_llm(ScriptedLLM(AGGREGATE, says("5,000円です")))
    await _send(client, line, "こんにちは")
    if cause == "slow":
        monkeypatch.setattr(line_reply, "_REPLY_TOKEN_SEC", 0)
    else:

        async def broken(**_):
            raise RuntimeError("expired")

        monkeypatch.setattr(line, "reply_text", broken)
    reply = await _send(client, line, "先月の食費は?")
    assert (reply["type"], reply["to"]) == ("push", "U_alice")


async def test_loading_failure_does_not_stop_the_answer(client, line, monkeypatch):
    async def broken(**_):
        raise RuntimeError("x")

    gateway.set_analyst_llm(ScriptedLLM(says("家計の質問に答えます")))
    await _send(client, line, "こんにちは")
    monkeypatch.setattr(line, "show_loading", broken)
    assert (await _send(client, line, "やあ"))["text"] == "家計の質問に答えます"


async def test_old_messages_are_not_used_and_then_purged(db_session):
    await seed(db_session)
    now = datetime(2026, 12, 26, tzinfo=UTC)
    who = {"household_id": HOUSEHOLD, "line_user_id": "U_alice"}
    for days in (31, 1, 0):
        await add_exchange(db_session, **who, question=f"q{days}", answer="a", now=now - timedelta(days=days))
    recent = await recent_messages(db_session, **who, since=now - timedelta(minutes=30), limit=20)
    assert [m.content for m in recent] == ["q0", "a"]
    assert await purge_conversations(db_session, now - timedelta(days=30)) == 2


def test_client_needs_url_and_key(monkeypatch):
    s = config.settings
    monkeypatch.setattr(s, "analyst_enabled", True)
    monkeypatch.setattr(s, "llm_gateway_url", "http://litellm:4000")
    monkeypatch.setattr(s, "llm_gateway_key", "")
    assert gateway.is_misconfigured()
    assert gateway.get_analyst_llm() is None
    monkeypatch.setattr(s, "llm_gateway_key", "sk-test")
    assert not gateway.is_misconfigured()
    assert gateway.get_analyst_llm()._extra_headers == {"x-litellm-enable-message-redaction": "true"}


def test_quick_reply_message_for_the_sdk():
    message = _text_message("どちら?", ("先月", "今月")).to_dict()
    assert [i["action"]["text"] for i in message["quickReply"]["items"]] == ["先月", "今月"]
    assert "quickReply" not in _text_message("はい", ()).to_dict()


def test_long_messages_are_cut_in_the_history():
    from services.line_analyst import HISTORY_CHARS, _history_text

    assert _history_text("短い") == "短い"
    assert len(_history_text("あ" * 5000)) == HISTORY_CHARS + 1
