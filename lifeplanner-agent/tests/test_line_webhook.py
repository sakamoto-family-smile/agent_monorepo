"""LINE Bot Webhook (/api/line/webhook) と `line_handler` の統合テスト。

方針:
  - LINE SDK を叩かずに済むよう `StubLineBotClient` を `set_line_bot_client` で差し込む
  - イベントはスタブの `events_to_return` に事前セットして webhook POST で再生する
  - DB 影響は後続の webhook 呼び出し (`/whoami` 等) で確認する
  - LLM は `client` fixture 内で `LLM_MOCK_MODE=true` にされているため外部呼出は発生しない
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from services.line_client import (
    InvalidSignatureError,
    LineEvent,
    LineFileEvent,
    LineTextEvent,
    set_line_bot_client,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Stub LINE client
# ---------------------------------------------------------------------------


class StubLineBotClient:
    """テスト用スタブ。parse_events の返却値とファイル内容を事前に仕込める。

    `reply_text` と `reply_flex` の両方を記録する。
    `replies[i]["text"]` は text 応答なら本文、flex 応答なら alt_text を格納する。
    これにより "text に <文字列> が含まれる" 系の既存アサートが
    Flex 化後も (alt_text を通じて) そのまま通る。
    """

    def __init__(self) -> None:
        self.events_to_return: list[LineEvent] = []
        self.file_content: bytes = b""
        self.raise_signature: bool = False
        self.replies: list[dict] = []
        self.close_called: bool = False
        # Flex 呼出時に意図的に失敗させるフラグ (フォールバックテスト用)
        self.fail_flex: bool = False

    def parse_events(self, *, body: bytes, signature: str):
        if self.raise_signature:
            raise InvalidSignatureError("stub: bad signature")
        return list(self.events_to_return)

    async def reply_text(self, *, reply_token: str, text: str, quick_replies=(), link=None) -> None:
        self.replies.append(
            {"type": "text", "reply_token": reply_token, "text": text}
        )

    async def reply_flex(
        self, *, reply_token: str, alt_text: str, contents: dict
    ) -> None:
        if self.fail_flex:
            raise RuntimeError("stub: flex disabled")
        self.replies.append(
            {
                "type": "flex",
                "reply_token": reply_token,
                "text": alt_text,
                "alt_text": alt_text,
                "contents": contents,
            }
        )

    async def push_text(self, *, line_user_id: str, text: str, quick_replies=(), link=None) -> None:
        self.replies.append({"type": "push", "to": line_user_id, "text": text})

    async def show_loading(self, *, line_user_id: str, seconds: int) -> None:
        pass

    async def get_message_content(self, *, message_id: str) -> bytes:
        return self.file_content

    async def close(self) -> None:
        self.close_called = True


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def stub(client):
    s = StubLineBotClient()
    set_line_bot_client(s)
    yield s
    set_line_bot_client(None)


def _text_event(text: str, *, user_id: str = "U_alice", reply_token: str = "rt") -> LineTextEvent:
    return LineTextEvent(
        event_type="text", line_user_id=user_id, reply_token=reply_token, text=text
    )


def _file_event(
    *,
    message_id: str = "m1",
    file_name: str = "mf.csv",
    file_size: int = 100,
    user_id: str = "U_alice",
    reply_token: str = "rt",
) -> LineFileEvent:
    return LineFileEvent(
        event_type="file",
        line_user_id=user_id,
        reply_token=reply_token,
        message_id=message_id,
        file_name=file_name,
        file_size=file_size,
    )


async def _post_webhook(client, body: bytes = b'{"events":[]}') -> dict:
    r = await client.post(
        "/api/line/webhook",
        content=body,
        headers={"X-Line-Signature": "stub", "Content-Type": "application/json"},
    )
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Route-level: 503 / 401
# ---------------------------------------------------------------------------


async def test_webhook_returns_503_when_line_not_configured(client):
    # fixture `stub` を使わず、LINE client 未設定のまま叩く
    set_line_bot_client(None)
    r = await client.post(
        "/api/line/webhook",
        content=b"{}",
        headers={"X-Line-Signature": "abc"},
    )
    assert r.status_code == 503


async def test_webhook_returns_401_when_signature_missing(client, stub):
    r = await client.post("/api/line/webhook", content=b"{}")
    assert r.status_code == 401


async def test_webhook_returns_401_on_invalid_signature(client, stub):
    stub.raise_signature = True
    r = await client.post(
        "/api/line/webhook",
        content=b"{}",
        headers={"X-Line-Signature": "wrong"},
    )
    assert r.status_code == 401


async def test_webhook_returns_200_and_counts_events(client, stub):
    stub.events_to_return = [_text_event("/help")]
    body = await _post_webhook(client)
    assert body == {"received": 1, "accepted": 1}
    assert len(stub.replies) == 1
    assert "help" in stub.replies[0]["text"].lower() or "/help" in stub.replies[0]["text"]


async def test_handler_exception_still_returns_200(client, stub, monkeypatch):
    """ハンドラ内部で例外が起きても LINE には 200 を返す。"""
    # routes.line は `from services.line_handler import handle_event` で
    # 名前を取り込んでいるため、その再束縛を差し替える。
    from routes import line as line_route

    async def boom(ev, deps):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(line_route, "handle_event", boom)

    stub.events_to_return = [_text_event("/help")]
    body = await _post_webhook(client)
    assert body == {"received": 1, "accepted": 1}
    # 黙って終わらず、失敗したことを本人に伝える
    assert [r["text"] for r in stub.replies] == [line_route.ERROR_REPLY]


# ---------------------------------------------------------------------------
# 許可した人は、全員が同じ世帯につながる
# ---------------------------------------------------------------------------


async def test_first_text_links_to_shared_household(client, stub):
    stub.events_to_return = [_text_event("こんにちは")]
    await _post_webhook(client)
    assert "はじめまして" in stub.replies[0]["text"]


async def test_all_allowed_users_share_one_household(client, stub):
    stub.events_to_return = [
        _text_event("/whoami", user_id="U_alice"),
        _text_event("/whoami", user_id="U_bob"),
    ]
    await _post_webhook(client)
    assert "LINE userId=U_alice" in stub.replies[0]["text"]
    assert "LINE userId=U_bob" in stub.replies[1]["text"]
    assert all("世帯ID=test-household" in r["text"] for r in stub.replies)


async def test_user_linked_to_another_household_is_moved_to_shared_one(client, stub):
    from repositories.household import ensure_household
    from repositories.line_link import create_link
    from services import database

    async with database.session_scope() as session:
        await ensure_household(session, "line-old", name="old")
        await create_link(session, line_user_id="U_alice", household_id="line-old")
        await session.commit()

    stub.events_to_return = [_text_event("/whoami")]
    await _post_webhook(client)
    assert "世帯ID=test-household" in stub.replies[0]["text"]


async def test_help_works_on_first_contact(client, stub):
    stub.events_to_return = [_text_event("/help")]
    await _post_webhook(client)
    assert "/whoami" in stub.replies[0]["text"]


@pytest.mark.parametrize("command", ["/link other-household", "/invite", "/unlink"])
async def test_household_switching_commands_are_gone(client, stub, command):
    stub.events_to_return = [_text_event(command), _text_event("/whoami")]
    await _post_webhook(client)
    assert "認識できない" in stub.replies[0]["text"]
    assert "世帯ID=test-household" in stub.replies[1]["text"]


# ---------------------------------------------------------------------------
# 許可リスト・二重処理・本文の上限・ログ
# ---------------------------------------------------------------------------


async def _count(model) -> int:
    from services import database
    from sqlalchemy import func, select

    async with database.session_scope() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_stranger_is_ignored_without_reply_or_household(client, stub):
    from models.db import Household, LineUserLink

    stub.events_to_return = [
        _text_event("こんにちは", user_id="U_stranger"),
        _file_event(user_id="U_stranger"),
    ]
    body = await _post_webhook(client)
    assert body == {"received": 2, "accepted": 0}
    assert stub.replies == []
    assert await _count(LineUserLink) == 0
    assert await _count(Household) == 0


async def test_empty_allowlist_denies_everyone(client, stub, monkeypatch):
    import config

    monkeypatch.setattr(config.settings, "allowed_line_users", {})
    stub.events_to_return = [_text_event("/help")]
    assert (await _post_webhook(client))["accepted"] == 0
    assert stub.replies == []


async def test_redelivered_event_is_processed_once(client, stub):
    event = LineTextEvent(
        event_type="text",
        line_user_id="U_alice",
        reply_token="rt",
        text="/help",
        webhook_event_id="01EVENT",
    )
    stub.events_to_return = [event]
    await _post_webhook(client)
    await _post_webhook(client)
    assert len(stub.replies) == 1


async def test_one_failing_event_does_not_stop_the_next(client, stub, monkeypatch):
    from routes import line as line_route

    original = line_route.handle_event

    async def fail_first(ev, deps):
        if ev.text == "boom":
            raise RuntimeError("kaboom")
        await original(ev, deps)

    monkeypatch.setattr(line_route, "handle_event", fail_first)
    stub.events_to_return = [_text_event("boom"), _text_event("/help")]
    await _post_webhook(client)
    assert stub.replies[0]["text"] == line_route.ERROR_REPLY
    assert "/whoami" in stub.replies[1]["text"]


async def test_failed_error_reply_is_not_raised(client, stub, monkeypatch):
    from routes import line as line_route

    async def boom(*args, **kwargs):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(line_route, "handle_event", boom)
    monkeypatch.setattr(stub, "reply_text", boom)
    stub.events_to_return = [_text_event("/help")]
    assert (await _post_webhook(client))["accepted"] == 1


async def test_oversized_body_is_rejected_before_parsing(client, stub):
    from routes.line import MAX_BODY_BYTES

    stub.events_to_return = [_text_event("/help")]
    r = await client.post(
        "/api/line/webhook",
        content=b"x" * (MAX_BODY_BYTES + 1),
        headers={"X-Line-Signature": "stub"},
    )
    assert r.status_code == 413
    assert stub.replies == []


async def test_logs_do_not_contain_text_or_user_id(client, stub, monkeypatch, caplog):
    from routes import line as line_route

    async def boom(ev, deps):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(line_route, "handle_event", boom)
    stub.events_to_return = [
        _text_event("給料は秘密です"),
        _text_event("給料は秘密です", user_id="U_stranger"),
    ]
    with caplog.at_level("DEBUG"):
        await _post_webhook(client)
    assert "handler failed" in caplog.text
    assert "not allowed" in caplog.text
    for secret in ("給料は秘密です", "U_alice", "U_stranger"):
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# /scenarios / /summarize / /compare
# ---------------------------------------------------------------------------


async def _create_scenarios(client, *, n: int = 2) -> list[int]:
    """test-household にシナリオを n 件作成する。シナリオ ID のリストを返す。"""
    ids: list[int] = []
    for i in range(n):
        r = await client.post(
            "/api/scenarios",
            json={
                "name": f"S{i}",
                "description": "",
                "primary_salary": "6000000",
                "start_year": 2026,
                "horizon_years": 30,
            },
        )
        assert r.status_code == 201
        ids.append(r.json()["id"])
    return ids


async def test_scenarios_empty_when_household_has_none(client, stub):
    stub.events_to_return = [_text_event("hi", user_id="U_alice")]
    await _post_webhook(client)
    stub.replies.clear()

    stub.events_to_return = [_text_event("/scenarios", user_id="U_alice")]
    await _post_webhook(client)
    assert "シナリオがまだ" in stub.replies[0]["text"]


async def test_scenarios_lists_ids_and_names(client, stub):
    ids = await _create_scenarios(client, n=2)

    stub.events_to_return = [_text_event("/scenarios", user_id="U_alice")]
    await _post_webhook(client)
    reply = stub.replies[0]["text"]
    assert f"{ids[0]}: S0" in reply
    assert f"{ids[1]}: S1" in reply


async def test_summarize_invokes_llm_and_replies_narrative(client, stub):
    ids = await _create_scenarios(client, n=1)

    stub.events_to_return = [_text_event(f"/summarize {ids[0]}", user_id="U_alice")]
    await _post_webhook(client)
    reply = stub.replies[0]["text"]
    # MockLLMClient は「【モック要約】」を含む文字列を返す
    assert "モック要約" in reply


async def test_summarize_rejects_non_numeric(client, stub):
    await _create_scenarios(client, n=1)
    stub.events_to_return = [_text_event("/summarize abc", user_id="U_alice")]
    await _post_webhook(client)
    assert "使い方" in stub.replies[0]["text"]


async def test_summarize_missing_scenario_returns_error(client, stub):
    await _create_scenarios(client, n=1)
    stub.events_to_return = [_text_event("/summarize 99999", user_id="U_alice")]
    await _post_webhook(client)
    assert "エラー" in stub.replies[0]["text"]


async def test_compare_requires_at_least_two_ids(client, stub):
    await _create_scenarios(client, n=2)
    stub.events_to_return = [_text_event("/compare 1", user_id="U_alice")]
    await _post_webhook(client)
    assert "使い方" in stub.replies[0]["text"]


async def test_compare_two_scenarios_returns_narrative(client, stub):
    ids = await _create_scenarios(client, n=2)
    stub.events_to_return = [
        _text_event(f"/compare {ids[0]} {ids[1]}", user_id="U_alice")
    ]
    await _post_webhook(client)
    assert "モック要約" in stub.replies[0]["text"]


# ---------------------------------------------------------------------------
# 未知コマンド / プレーンテキスト
# ---------------------------------------------------------------------------


async def test_unknown_slash_command_when_linked_shows_hint(client, stub):
    stub.events_to_return = [_text_event("hi", user_id="U_alice")]
    await _post_webhook(client)
    stub.replies.clear()

    stub.events_to_return = [_text_event("/foo bar", user_id="U_alice")]
    await _post_webhook(client)
    assert "認識できない" in stub.replies[0]["text"]


async def test_plain_text_when_linked_shows_hint(client, stub):
    stub.events_to_return = [_text_event("hi", user_id="U_alice")]
    await _post_webhook(client)
    stub.replies.clear()

    stub.events_to_return = [_text_event("adhoc talk", user_id="U_alice")]
    await _post_webhook(client)
    assert "認識できない" in stub.replies[0]["text"]


# ---------------------------------------------------------------------------
# File (CSV) 取込
# ---------------------------------------------------------------------------


async def test_file_too_large_rejected(client, stub):
    # 自動連携
    stub.events_to_return = [_text_event("hi", user_id="U_alice")]
    await _post_webhook(client)
    stub.replies.clear()

    stub.events_to_return = [_file_event(user_id="U_alice", file_size=10 * 1024 * 1024)]
    await _post_webhook(client)
    assert "大きすぎます" in stub.replies[0]["text"]


async def test_file_with_invalid_csv_returns_error(client, stub):
    stub.events_to_return = [_text_event("hi", user_id="U_alice")]
    await _post_webhook(client)
    stub.replies.clear()

    stub.file_content = b"not a valid csv, missing columns"
    stub.events_to_return = [_file_event(user_id="U_alice", file_size=30)]
    await _post_webhook(client)
    assert "CSV の解析に失敗" in stub.replies[0]["text"]


async def test_file_with_valid_csv_imports_transactions(client, stub):
    from tests.fixtures.build_sample_csv import build_csv

    # 最初のメッセージがファイルでも取り込める
    csv_bytes = build_csv()
    stub.file_content = csv_bytes
    stub.events_to_return = [_file_event(user_id="U_alice", file_size=len(csv_bytes))]
    await _post_webhook(client)

    reply = stub.replies[0]["text"]
    assert "取り込みました。新規 5・更新 0・取り消し 0" in reply
    assert "期間がわからない" in reply  # mf.csv という名前なので

    # /api/transactions で確認 (レスポンスは envelope 形式)
    r = await client.get(
        "/api/transactions",
        headers={"X-Household-ID": "test-household"},
        params={"start": "2026-04-01", "end": "2026-04-30"},
    )
    assert r.status_code == 200
    assert len(r.json()["items"]) == 3


async def test_confirm_without_held_import(client, stub):
    stub.events_to_return = [_text_event("取り込み 確定")]
    await _post_webhook(client)
    assert "確定待ちの取り込みはありません" in stub.replies[0]["text"]


async def test_held_import_is_applied_by_confirm_text(client, stub):
    from tests.fixtures.build_sample_csv import build_csv

    def rows(count: int) -> bytes:
        return build_csv(
            {"計算対象": "1", "日付": "2026/04/01", "内容": "店", "金額（円）": "-100",
             "保有金融機関": "銀行", "大項目": "食費", "中項目": "食料品", "振替": "0",
             "ID": f"id-{i}"}
            for i in range(count)
        )

    name = "収入・支出詳細_2026-04-01_2026-04-30.csv"
    for count in (10, 4):
        stub.file_content = rows(count)
        stub.events_to_return = [_file_event(file_name=name)]
        await _post_webhook(client)
    assert stub.replies[0]["text"] == (
        "2026年4月分を取り込みました。新規 10・更新 0・取り消し 0"
    )
    assert "6 件が取り消されます" in stub.replies[1]["text"]

    stub.events_to_return = [_text_event("取り込み　確定", user_id="U_bob")]
    await _post_webhook(client)
    assert stub.replies[2]["text"] == (
        "2026年4月分を取り込みました。新規 0・更新 0・取り消し 6"
    )


# ---------------------------------------------------------------------------
# Real SDK: 署名検証が HMAC-SHA256 ベースで動く (統合確認)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Flex Message: /scenarios, /summarize, /compare
# ---------------------------------------------------------------------------


async def test_scenarios_sends_flex_carousel(client, stub):
    ids = await _create_scenarios(client, n=2)

    stub.events_to_return = [_text_event("/scenarios", user_id="U_alice")]
    await _post_webhook(client)

    reply = stub.replies[0]
    assert reply["type"] == "flex"
    contents = reply["contents"]
    assert contents["type"] == "carousel"
    assert len(contents["contents"]) == 2
    bubble_ids = [
        bubble["body"]["contents"][0]["text"] for bubble in contents["contents"]
    ]
    assert bubble_ids == [f"#{ids[0]}", f"#{ids[1]}"]
    # 各 bubble に /summarize ボタンが入る
    for bubble in contents["contents"]:
        action = bubble["footer"]["contents"][0]["action"]
        assert action["type"] == "message"
        assert action["text"].startswith("/summarize ")


async def test_summarize_sends_flex_bubble_with_title(client, stub):
    ids = await _create_scenarios(client, n=1)

    stub.events_to_return = [_text_event(f"/summarize {ids[0]}", user_id="U_alice")]
    await _post_webhook(client)

    reply = stub.replies[0]
    assert reply["type"] == "flex"
    contents = reply["contents"]
    assert contents["type"] == "bubble"
    title = contents["header"]["contents"][0]["text"]
    assert "S0 の要約" in title
    body_text = contents["body"]["contents"][0]["text"]
    assert "モック要約" in body_text


async def test_compare_sends_flex_bubble_with_comparison_title(client, stub):
    ids = await _create_scenarios(client, n=2)

    stub.events_to_return = [
        _text_event(f"/compare {ids[0]} {ids[1]}", user_id="U_alice")
    ]
    await _post_webhook(client)

    reply = stub.replies[0]
    assert reply["type"] == "flex"
    title = reply["contents"]["header"]["contents"][0]["text"]
    assert "比較:" in title
    assert "S0" in title and "S1" in title


async def test_flex_failure_falls_back_to_text(client, stub):
    """reply_flex が例外を吐いたら reply_text にフォールバックする。"""
    ids = await _create_scenarios(client, n=2)
    stub.fail_flex = True

    stub.events_to_return = [_text_event("/scenarios", user_id="U_alice")]
    await _post_webhook(client)
    reply = stub.replies[0]
    assert reply["type"] == "text"
    assert f"{ids[0]}: S0" in reply["text"]


# ---------------------------------------------------------------------------
# Flex JSON structure (unit)
# ---------------------------------------------------------------------------


async def test_flex_narrative_bubble_truncates_long_body():
    from services.line_flex import narrative_bubble

    body = "x" * 5000
    bubble = narrative_bubble(title="title", body_text=body)
    text = bubble["body"]["contents"][0]["text"]
    assert len(text) <= 1800
    assert text.endswith("…")


async def test_flex_scenarios_carousel_caps_at_ten():
    from services.line_flex import scenarios_carousel

    scenarios = [(i, f"S{i}", None) for i in range(15)]
    carousel = scenarios_carousel(scenarios)
    assert len(carousel["contents"]) == 10


async def test_flex_scenario_bubble_includes_description_when_present():
    from services.line_flex import scenarios_carousel

    carousel = scenarios_carousel([(1, "Base", "家族プランA"), (2, "Alt", None)])
    first_body = carousel["contents"][0]["body"]["contents"]
    texts = [c["text"] for c in first_body]
    assert "家族プランA" in texts
    second_body = carousel["contents"][1]["body"]["contents"]
    # description 無しなら 2 行のみ
    assert len(second_body) == 2


# ---------------------------------------------------------------------------
# Real SDK
# ---------------------------------------------------------------------------


async def test_real_sdk_parse_events_verifies_signature():
    """LineBotSdkClient.parse_events が正しい署名を通し、誤った署名を弾くことを確認。

    SDK の AsyncApiClient は生成時に asyncio 実行ループを必要とするため async で走らせる。
    ネットワークは叩かない。
    """
    from services.line_client import LineBotSdkClient

    secret = "testsecret"
    body = json.dumps({"events": []}).encode("utf-8")
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    good_sig = base64.b64encode(mac).decode("utf-8")

    line_client = LineBotSdkClient(
        channel_secret=secret, channel_access_token="dummy"
    )
    try:
        events = line_client.parse_events(body=body, signature=good_sig)
        assert events == []

        with pytest.raises(InvalidSignatureError):
            line_client.parse_events(body=body, signature="wrongsig")
    finally:
        await line_client.close()


async def test_real_sdk_ignores_group_messages():
    from services.line_client import LineBotSdkClient

    def message(source: dict, event_id: str) -> dict:
        return {
            "type": "message",
            "mode": "active",
            "timestamp": 1,
            "source": source,
            "webhookEventId": event_id,
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "rt",
            "message": {"type": "text", "id": "1", "text": "hi", "quoteToken": "q"},
        }

    body = json.dumps(
        {
            "destination": "U_bot",
            "events": [
                message({"type": "user", "userId": "U_alice"}, "E1"),
                message({"type": "group", "groupId": "G", "userId": "U_alice"}, "E2"),
                message({"type": "room", "roomId": "R", "userId": "U_alice"}, "E3"),
            ],
        }
    ).encode()
    signature = base64.b64encode(
        hmac.new(b"testsecret", body, hashlib.sha256).digest()
    ).decode()

    line_client = LineBotSdkClient(
        channel_secret="testsecret", channel_access_token="dummy"
    )
    try:
        events = line_client.parse_events(body=body, signature=signature)
    finally:
        await line_client.close()
    assert [e.webhook_event_id for e in events] == ["E1"]
