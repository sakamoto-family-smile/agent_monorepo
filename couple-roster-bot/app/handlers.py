"""イベント 1 件 → 返信のメッセージ。DB は同期の Connection で読む (webhook がスレッドで呼ぶ)。"""
from __future__ import annotations

from typing import Any

from sqlalchemy.engine import Connection

from app import commands as cmd
from app.line.events import LineEvent
from app.line.messages import entries_carousel, message_item, postback_item, text
from app.repositories import entries as repo

PAGE_SIZE = 10

HELP_TEXT = (
    "📒 名簿の使い方\n"
    "・検索 山田 … 名前・ふりがな・住所・メモから探す\n"
    "・一覧 … ふりがな順に 10 人ずつ\n"
    "・一覧 親戚 … 間柄（父 / 母 / 兄弟姉妹 / 祖父母 / 子 / 親戚 / 友人・知人 / 仕事関係 / その他）や\n"
    "　　夫側・妻側で絞る\n"
    "・使い方 … この説明\n"
    "\n"
    "登録・編集のフォームと「書き出し」は準備中です。"
)

EXPORT_NOT_READY = "「書き出し」は準備中です。もう少しお待ちください。"


def _help_quick_reply() -> list[dict[str, Any]]:
    return [message_item("一覧", "一覧"), message_item("使い方", "使い方")]


def _search(conn: Connection, c: cmd.Search) -> list[dict[str, Any]]:
    page = repo.search(conn, c.query, limit=PAGE_SIZE, offset=c.offset)
    if page.total == 0:
        return [text(f"「{c.query}」に当てはまる人はいませんでした。", _help_quick_reply())]
    quick = None
    if page.next_offset is not None:
        quick = [postback_item("次へ", cmd.search_postback(c.query, page.next_offset), "次へ")]
    shown = f"{page.offset + 1}〜{page.offset + len(page.items)}"
    summary = text(f"「{c.query}」: {page.total} 人（{shown} 人目）", quick)
    return [entries_carousel(f"「{c.query}」の検索結果 {page.total} 人", page.items), summary]


def _list(conn: Connection, c: cmd.ListEntries) -> list[dict[str, Any]]:
    page = repo.list_entries(conn, relation=c.relation, side=c.side, limit=PAGE_SIZE, offset=c.offset)
    label = c.relation or c.side or "全員"
    if page.total == 0:
        return [text(f"{label}: まだ登録がありません。", _help_quick_reply())]
    quick = None
    if page.next_offset is not None:
        quick = [postback_item("次へ", cmd.list_postback(c, page.next_offset), "次へ")]
    shown = f"{page.offset + 1}〜{page.offset + len(page.items)}"
    summary = text(f"{label}: {page.total} 人（{shown} 人目）", quick)
    return [entries_carousel(f"{label}の一覧 {page.total} 人", page.items), summary]


def run(conn: Connection, command: cmd.Command) -> list[dict[str, Any]]:
    match command:
        case cmd.Search():
            return _search(conn, command)
        case cmd.ListEntries():
            return _list(conn, command)
        case cmd.Export():
            return [text(EXPORT_NOT_READY)]
        case cmd.Invalid(message=message):
            return [text(message)]
        case cmd.Help() | cmd.Unknown():
            return [text(HELP_TEXT, _help_quick_reply())]
    return []


def handle(conn: Connection, ev: LineEvent) -> list[dict[str, Any]]:
    if ev.type == "follow":
        return [text("友だち追加ありがとうございます。\n\n" + HELP_TEXT, _help_quick_reply())]
    if ev.type == "postback" and ev.postback_data:
        return run(conn, cmd.parse_postback(ev.postback_data))
    if ev.type == "message" and ev.message_type == "text" and ev.text:
        return run(conn, cmd.parse_text(ev.text))
    if ev.type == "message":
        return [text("文字で送ってください。「使い方」でコマンドの一覧が出ます。")]
    return []
