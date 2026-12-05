"""イベント 1 件 → 返信のメッセージ。DB は同期の Connection で読む (webhook がスレッドで呼ぶ)。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.engine import Connection

from app import commands as cmd
from app import roster
from app.config import Settings
from app.dedupe import LEVEL_LABEL
from app.deps import Deps
from app.importer.service import Prepared, PrepareStatus, prepare_sheet
from app.line.events import LineEvent
from app.line.messages import (
    duplicate_bubble,
    entries_carousel,
    message_item,
    postback_item,
    text,
    uri_button,
)
from app.ocr import service as ocr_service
from app.repositories import entries as repo
from app.sheets.export import ExportResult, Status, run_export
from app.sheets.layout import describe

PAGE_SIZE = 10
# 重複の組は 1 回に 10 組まで (Flex のカルーセルは 12 個まで)
MAX_PAIRS = 10

HELP_TEXT = (
    "📒 名簿の使い方\n"
    "・登録 … 登録のフォームを開く\n"
    "・検索 山田 … 名前・ふりがな・住所・メモから探す（カードの「編集する」で直す・消す）\n"
    "・一覧 … ふりがな順に 10 人ずつ\n"
    "・一覧 親戚 … 間柄（父 / 母 / 兄弟姉妹 / 祖父母 / 子 / 親戚 / 友人・知人 / 仕事関係 / その他）や\n"
    "　　夫側・妻側で絞る\n"
    "・重複 … 同じ人が二重に登録されていないか調べる\n"
    "・書き出し … 全員をスプレッドシートに書き出す（年賀状ソフトへの読み込みにも）\n"
    "・取り込み … スプレッドシートで直した行・足した行を、確認してから名簿に入れる\n"
    "・写真 … 年賀状・封筒・名刺の写真を送ると、名前と住所を読み取ってフォームに入れる（確かめてから保存）\n"
    "・使い方 … この説明"
)

EXPORT_NOT_CONFIGURED = (
    "スプレッドシートへの書き出しはまだ設定されていません。\n"
    "config/local.env の SHEETS_SPREADSHEET_ID と、サービスアカウントの鍵（GOOGLE_APPLICATION_CREDENTIALS）を設定してください。"
)
FORM_NOT_READY = "登録のフォームはまだ設定されていません（LIFF_ID が未設定）。"


@dataclass(frozen=True)
class Later:
    """DB のトランザクションを閉じてから動かす処理 (ネットワークを使う書き出しなど)。"""

    run: Callable[[], list[dict[str, Any]]]


@dataclass(frozen=True)
class Background:
    """すぐに reply を返し、時間のかかる処理 (写真の読み取り) はレスポンスの後に動かす。結果は処理の側で push する。"""

    reply: list[dict[str, Any]]
    task: Callable[[], Awaitable[None]]


Result = list[dict[str, Any]] | Later | Background


@dataclass(frozen=True)
class Ctx:
    conn: Connection
    deps: Deps
    user_id: str

    @property
    def settings(self) -> Settings:
        return self.deps.settings

    def edit_url(self, entry_id: int) -> str | None:
        return self.settings.liff_url(f"?id={entry_id}")


def _help_quick_reply() -> list[dict[str, Any]]:
    return [message_item("登録", "登録"), message_item("一覧", "一覧"), message_item("使い方", "使い方")]


def _search(ctx: Ctx, c: cmd.Search) -> list[dict[str, Any]]:
    page = repo.search(ctx.conn, c.query, limit=PAGE_SIZE, offset=c.offset)
    if page.total == 0:
        return [text(f"「{c.query}」に当てはまる人はいませんでした。", _help_quick_reply())]
    quick = None
    if page.next_offset is not None:
        quick = [postback_item("次へ", cmd.search_postback(c.query, page.next_offset), "次へ")]
    shown = f"{page.offset + 1}〜{page.offset + len(page.items)}"
    summary = text(f"「{c.query}」: {page.total} 人（{shown} 人目）", quick)
    return [entries_carousel(f"「{c.query}」の検索結果 {page.total} 人", page.items, ctx.edit_url), summary]


def _list(ctx: Ctx, c: cmd.ListEntries) -> list[dict[str, Any]]:
    page = repo.list_entries(ctx.conn, relation=c.relation, side=c.side, limit=PAGE_SIZE, offset=c.offset)
    label = c.relation or c.side or "全員"
    if page.total == 0:
        return [text(f"{label}: まだ登録がありません。", _help_quick_reply())]
    quick = None
    if page.next_offset is not None:
        quick = [postback_item("次へ", cmd.list_postback(c, page.next_offset), "次へ")]
    shown = f"{page.offset + 1}〜{page.offset + len(page.items)}"
    summary = text(f"{label}: {page.total} 人（{shown} 人目）", quick)
    return [entries_carousel(f"{label}の一覧 {page.total} 人", page.items, ctx.edit_url), summary]


def _register(ctx: Ctx) -> list[dict[str, Any]]:
    url = ctx.settings.liff_url()
    if url is None:
        return [text(FORM_NOT_READY)]
    button = {k: v for k, v in uri_button("フォームを開く", url, style="primary").items() if v is not None}
    return [
        {
            "type": "flex",
            "altText": "登録のフォームを開く",
            "contents": {
                "type": "bubble",
                "size": "kilo",
                "body": {
                    "type": "box",
                    "layout": "vertical",
                    "spacing": "md",
                    "contents": [
                        {"type": "text", "text": "名簿に登録", "weight": "bold", "size": "lg"},
                        {
                            "type": "text",
                            "text": "郵便番号を入れると住所が入ります。同じ人がいれば保存の前に知らせます。",
                            "size": "xs",
                            "wrap": True,
                            "color": "#8a8a8a",
                        },
                        button,
                    ],
                },
            },
        }
    ]


def _duplicates(ctx: Ctx) -> list[dict[str, Any]]:
    pairs, total = roster.duplicate_pairs(ctx.conn, limit=MAX_PAIRS)
    if not pairs:
        return [text("重複の疑いは見つかりませんでした。")]
    bubbles = [duplicate_bubble(p.a, p.b, LEVEL_LABEL[p.level], p.reasons, ctx.edit_url) for p in pairs]
    more = f"（先頭の {len(pairs)} 組）" if total > len(pairs) else ""
    summary = text(
        f"重複の疑いが {total} 組あります{more}。\n"
        "同じ人なら、片方を開いて内容をまとめ、もう片方を削除してください。"
    )
    flex = {
        "type": "flex",
        "altText": f"重複の疑い {total} 組",
        "contents": {"type": "carousel", "contents": bubbles},
    }
    return [flex, summary]


def export_messages(result: ExportResult) -> list[dict[str, Any]]:
    match result.status:
        case Status.OK:
            return [text(f"📤 名簿を書き出しました（{result.row_count} 人）。\n{result.url}")]
        case Status.NOT_CONFIGURED:
            return [text(EXPORT_NOT_CONFIGURED)]
        case Status.BUSY:
            return [text("いま別の書き出しが動いています。少し待ってからもう一度送ってください。")]
        case Status.SHARED_TOO_WIDELY:
            return [
                text(
                    "⚠️ スプレッドシートの共有が広すぎるので、書き出しを止めました。\n"
                    + "\n".join(f"・{p}" for p in result.problems)
                    + f"\n\n共有を二人だけにしてから、もう一度送ってください。\n{result.url}"
                )
            ]
        case Status.PENDING_CHANGES:
            return [
                text(
                    "⚠️ スプレッドシートに、まだ名簿に入っていない変更があります: "
                    + describe(result.pending)
                    + "\n\n先に「取り込み」で名簿に入れてください。"
                    "変更を捨てて書き出すときは「書き出し 上書き」と送ってください。\n"
                    + result.url,
                    [message_item("取り込み", "取り込み"), message_item("書き出し 上書き", "書き出し 上書き")],
                )
            ]
    return [text("⚠️ " + (result.error or "書き出しに失敗しました。"))]


IMPORT_LABELS = (
    ("new", "新規"),
    ("update", "更新"),
    ("duplicate", "重複の疑い"),
    ("conflict", "競合（名簿を優先）"),
    ("error", "エラー"),
    ("unchanged", "変更なし"),
)


def import_summary(summary: dict[str, int]) -> str:
    return "・".join(f"{label} {summary.get(key, 0)}" for key, label in IMPORT_LABELS if summary.get(key, 0))


def import_messages(prepared: Prepared, settings: Settings) -> list[dict[str, Any]]:
    match prepared.status:
        case PrepareStatus.NOT_CONFIGURED:
            return [text(EXPORT_NOT_CONFIGURED)]
        case PrepareStatus.SHARED_TOO_WIDELY:
            return [
                text(
                    "⚠️ スプレッドシートの共有が広すぎるので、取り込みを止めました。\n"
                    + "\n".join(f"・{p}" for p in prepared.problems)
                )
            ]
        case PrepareStatus.EMPTY | PrepareStatus.INVALID_TABLE | PrepareStatus.ERROR:
            return [text("⚠️ " + prepared.message)]
    summary = import_summary(prepared.summary)
    if not prepared.has_changes:
        return [text(f"スプレッドシートに、名簿に入れる変更はありませんでした（{summary}）。")]
    url = settings.liff_url(f"?import={prepared.import_id}")
    body = f"📥 スプレッドシートを読みました: {summary}\n"
    if prepared.summary.get("needs_choice"):
        body += f"扱いを選ぶ行が {prepared.summary['needs_choice']} 行あります。\n"
    if url is None:
        return [text(body + f"確定は CLI で: python -m app.cli import-apply {prepared.import_id}")]
    body += "確認画面で中身を見て「確定」を押すと名簿に入ります（24 時間有効）。"
    button = {k: v for k, v in uri_button("確認して取り込む", url, style="primary").items() if v is not None}
    return [
        text(body),
        {
            "type": "flex",
            "altText": "取り込みの確認画面を開く",
            "contents": {
                "type": "bubble",
                "size": "kilo",
                "body": {"type": "box", "layout": "vertical", "contents": [button]},
            },
        },
    ]


def _import(ctx: Ctx) -> Later:
    deps, by = ctx.deps, ctx.user_id

    def later() -> list[dict[str, Any]]:
        prepared = prepare_sheet(deps.engine, deps.sheets, deps.settings, by=by, clock=deps.clock)
        return import_messages(prepared, deps.settings)

    return Later(later)


def _export(ctx: Ctx, force: bool) -> Later:
    deps, by = ctx.deps, ctx.user_id

    def later() -> list[dict[str, Any]]:
        return export_messages(
            run_export(deps.engine, deps.sheets, deps.settings, by=by, clock=deps.clock, force=force)
        )

    return Later(later)


def _photo(ctx: Ctx, ev: LineEvent) -> Result:
    deps, by, message_id = ctx.deps, ctx.user_id, ev.message_id or ""
    if deps.ocr is None:
        return [text(ocr_service.NOT_ENABLED)]
    # 複数枚まとめて送られたときは 1 通目にだけ「読み取っています」と返す
    index = (ev.raw.get("message") or {}).get("imageSet", {}).get("index", 1)
    reply = [text(ocr_service.READING)] if index in (None, 1) else []

    async def task() -> None:
        await ocr_service.read_photo(deps, by, message_id)

    return Background(reply=reply, task=task)


def run(ctx: Ctx, command: cmd.Command) -> Result:
    match command:
        case cmd.Search():
            return _search(ctx, command)
        case cmd.ListEntries():
            return _list(ctx, command)
        case cmd.Register():
            return _register(ctx)
        case cmd.Duplicates():
            return _duplicates(ctx)
        case cmd.Export(force=force):
            return _export(ctx, force)
        case cmd.Import():
            return _import(ctx)
        case cmd.Invalid(message=message):
            return [text(message)]
        case cmd.Help() | cmd.Unknown():
            return [text(HELP_TEXT, _help_quick_reply())]
    return []


def handle(conn: Connection, ev: LineEvent, deps: Deps) -> Result:
    ctx = Ctx(conn=conn, deps=deps, user_id=ev.user_id or "")
    if ev.type == "follow":
        return [text("友だち追加ありがとうございます。\n\n" + HELP_TEXT, _help_quick_reply())]
    if ev.type == "postback" and ev.postback_data:
        return run(ctx, cmd.parse_postback(ev.postback_data))
    if ev.type == "message" and ev.message_type == "text" and ev.text:
        return run(ctx, cmd.parse_text(ev.text))
    if ev.type == "message" and ev.message_type == "image":
        return _photo(ctx, ev)
    if ev.type == "message":
        return [text("文字か写真で送ってください。「使い方」でコマンドの一覧が出ます。")]
    return []
