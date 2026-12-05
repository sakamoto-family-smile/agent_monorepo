"""Webhook (署名・許可リスト・重複排除・コマンド)。SQLite と Postgres の両方で流す。"""
from __future__ import annotations

import logging
from dataclasses import replace

import pytest
import sqlalchemy as sa

from app.db.tables import processed_events

from conftest import KANA_SUFFIX, LIFF_ID, STRANGER, WIFE, Env, add


async def test_rejects_bad_signature(env: Env) -> None:
    res = await env.post(env.text_event("使い方"), sign="invalid")
    assert res.status_code == 401
    assert env.line.replies == []


async def test_rejects_missing_signature(env: Env) -> None:
    res = await env.client.post("/api/line/webhook", content=b"{}")
    assert res.status_code == 401


async def test_rejects_too_large_body(env: Env) -> None:
    res = await env.client.post(
        "/api/line/webhook", content=b"x" * (1024 * 1024 + 1), headers={"X-Line-Signature": "x"}
    )
    assert res.status_code == 413


async def test_ignores_stranger_without_reply(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    add(env.engine)
    with caplog.at_level(logging.INFO):
        assert await env.send("検索 山田", user=STRANGER) == []
    assert STRANGER not in caplog.text
    assert "dropped event" in caplog.text


async def test_ignores_group_messages(env: Env) -> None:
    ev = env.text_event("使い方")
    ev["source"] = {"type": "group", "groupId": "Cxxx", "userId": WIFE}
    await env.post(ev)
    assert env.line.replies == []


async def test_help_and_unknown_text(env: Env) -> None:
    for body in ("使い方", "こんにちは"):
        messages = await env.send(body)
        assert "名簿の使い方" in messages[0]["text"]


async def test_search_returns_cards(env: Env) -> None:
    add(env.engine, name="山田 太郎")
    add(env.engine, name="佐藤 花子", kana="さとう はなこ", address1="大阪府")
    messages = await env.send("検索 やまだ", user=WIFE)
    carousel, summary = messages
    assert carousel["type"] == "flex"
    bubbles = carousel["contents"]["contents"]
    assert len(bubbles) == 1
    assert "山田 太郎" in str(bubbles[0])
    assert summary["text"].startswith("「やまだ」: 1 人")
    assert "quickReply" not in summary


async def test_search_with_no_result(env: Env) -> None:
    messages = await env.send("検索 鈴木")
    assert "いませんでした" in messages[0]["text"]


async def test_list_pages_with_next_button(env: Env) -> None:
    for i in range(13):
        add(env.engine, name=f"親戚{i:02d}", kana="しんせき" + KANA_SUFFIX[i])
    messages = await env.send("一覧 親戚")
    assert len(messages[0]["contents"]["contents"]) == 10
    item = messages[1]["quickReply"]["items"][0]["action"]
    assert item["label"] == "次へ"
    await env.post(env.postback_event(item["data"]))
    second = env.line.last()
    assert len(second[0]["contents"]["contents"]) == 3
    assert "11〜13 人目" in second[1]["text"]
    assert "quickReply" not in second[1]


async def test_list_with_bad_filter_explains(env: Env) -> None:
    messages = await env.send("一覧 いとこ")
    assert "親戚" in messages[0]["text"]


async def test_export_writes_sheet_and_replies_link(env: Env) -> None:
    add(env.engine)
    messages = await env.send("書き出し")
    assert "書き出しました（1 人）" in messages[0]["text"]
    assert "https://docs.google.com/spreadsheets/d/sheet-123/edit" in messages[0]["text"]
    assert env.sheets.writes == 1


async def test_export_stops_on_pending_changes_then_force(env: Env) -> None:
    add(env.engine)
    await env.send("書き出し")
    env.sheets.sheets["名簿"].append(["親戚", "", "新しい人", "", "", "東京都", "", "", "", "", ""])
    messages = await env.send("書き出し")
    assert "新しい行 1（3行目）" in messages[0]["text"]
    assert [i["action"]["text"] for i in messages[0]["quickReply"]["items"]] == ["取り込み", "書き出し 上書き"]
    assert env.sheets.writes == 1
    messages = await env.send("書き出し 上書き")
    assert "書き出しました" in messages[0]["text"]
    assert env.sheets.writes == 2


async def test_export_not_configured(env: Env) -> None:
    env.deps = replace(env.deps, sheets=None)
    env.client._transport.app.state.deps = env.deps  # type: ignore[attr-defined]
    messages = await env.send("書き出し")
    assert "SHEETS_SPREADSHEET_ID" in messages[0]["text"]


async def test_export_with_bad_argument(env: Env) -> None:
    messages = await env.send("書き出し 全部")
    assert "書き出し 上書き" in messages[0]["text"]


async def test_follow_event_sends_help(env: Env) -> None:
    await env.post(env.event("follow"))
    assert "友だち追加" in env.line.last_text()


async def test_non_text_message(env: Env) -> None:
    await env.post(env.event(message={"type": "sticker", "id": "1", "packageId": "1", "stickerId": "1"}))
    assert "文字か写真で送って" in env.line.last_text()


async def test_same_event_is_processed_once(env: Env) -> None:
    ev = env.text_event("使い方")
    await env.post(ev)
    await env.post(ev)
    assert len(env.line.replies) == 1
    with env.engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(processed_events)).scalar_one() == 1


async def test_redelivered_event_is_not_replied(env: Env) -> None:
    await env.post(env.text_event("使い方", redelivery=True))
    assert env.line.replies == []


async def test_handler_error_replies_and_allows_retry(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from app import handlers

    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(handlers, "handle", boom)
    ev = env.text_event("使い方")
    res = await env.post(ev)
    assert res.status_code == 200
    assert "エラー" in env.line.last_text()
    # 失敗したイベントは「処理済み」にならない (再送されたらやり直せる)
    with env.engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(processed_events)).scalar_one() == 0


async def test_reply_failure_does_not_break_webhook(env: Env) -> None:
    env.line.fail = True
    res = await env.post(env.text_event("使い方"))
    assert res.status_code == 200


async def test_returns_503_when_line_is_not_configured(env: Env) -> None:
    env.set_settings(line_channel_secret="")
    res = await env.post(env.text_event("使い方"))
    assert res.status_code == 503


async def test_health(env: Env) -> None:
    res = await env.client.get("/health")
    assert res.json() == {"ok": True}


async def test_long_search_query_still_pages(env: Env) -> None:
    long_word = "東京都千代田区千代田一丁目一番一号ほげほげ"
    for i in range(11):
        add(env.engine, name=f"親戚{i:02d}", kana="しんせき" + KANA_SUFFIX[i], note=long_word * 2)
    messages = await env.send("検索 " + long_word * 2)
    data = messages[1]["quickReply"]["items"][0]["action"]["data"]
    assert len(data) <= 300
    await env.post(env.postback_event(data))
    assert "11〜11 人目" in env.line.last_text()


# ── PR2: フォームへの導線と重複 ─────────────────────────────────────────────


async def test_cards_have_edit_button_to_liff(env: Env) -> None:
    entry = add(env.engine)
    messages = await env.send("検索 山田")
    footer = messages[0]["contents"]["contents"][0]["footer"]
    action = footer["contents"][0]["action"]
    assert action == {"type": "uri", "label": "編集する", "uri": f"https://liff.line.me/{LIFF_ID}?id={entry.id}"}


async def test_cards_have_no_edit_button_without_liff(env: Env) -> None:
    add(env.engine)
    env.set_settings(liff_id="")
    messages = await env.send("一覧")
    assert "footer" not in messages[0]["contents"]["contents"][0]


async def test_register_opens_form(env: Env) -> None:
    messages = await env.send("登録")
    assert f"https://liff.line.me/{LIFF_ID}" in str(messages[0])
    env.set_settings(liff_id="")
    messages = await env.send("登録")
    assert "LIFF_ID" in messages[0]["text"]


async def test_duplicates_command(env: Env) -> None:
    assert "見つかりませんでした" in (await env.send("重複"))[0]["text"]
    a = add(env.engine, name="山田 太郎", address1="東京都千代田区千代田1-1")
    b = add(env.engine, name="山田太郎", address1="東京都千代田区千代田一丁目1番", postal_code=None)
    add(env.engine, name="山田 花子", kana="やまだ はなこ", address1="東京都千代田区千代田1-1")  # 同じ住所は出さない
    c = add(env.engine, name="佐藤 一郎", kana="さとう いちろう", postal_code="530-0001", address1="大阪府")
    d = add(env.engine, name="佐藤 一郎", kana="さとう いちろう", postal_code="460-0001", address1="愛知県")
    messages = await env.send("重複")
    bubbles = messages[0]["contents"]["contents"]
    assert len(bubbles) == 2
    first, second = str(bubbles[0]), str(bubbles[1])
    assert "同じ人（名前・住所）" in first and f"id {a.id}" in first and f"id {b.id}" in first
    assert "同じ人かも" in second and f"id {c.id}" in second and f"id {d.id}" in second
    assert "2 組" in messages[1]["text"]
    assert bubbles[0]["footer"]["contents"][1]["action"]["uri"].endswith(f"?id={b.id}")


async def test_duplicates_command_limits_pairs(env: Env) -> None:
    for i in range(12):
        add(env.engine, name=f"同名{i}", kana=None, address1=f"東京都{i}")
        add(env.engine, name=f"同名{i}", kana=None, address1=f"大阪府{i}")
    messages = await env.send("重複")
    assert len(messages[0]["contents"]["contents"]) == 10
    assert "12 組あります（先頭の 10 組）" in messages[1]["text"]
