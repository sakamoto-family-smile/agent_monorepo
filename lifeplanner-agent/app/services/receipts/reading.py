"""保存してある写真 1 枚を読み取り、結果を DB に入れて、LINE に送る文を作る。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from models.db import Receipt
from repositories.receipt import delete_receipt, same_purchases, unconfirmed_receipts
from services.receipts import store
from services.receipts.content import save, show
from services.receipts.learned import apply_learned
from services.receipts.matching import match_note
from services.receipts.parse import NO_ITEMS, ReadReceipt, needs_label, problems
from services.receipts.reader import ReadError, ReceiptReader
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

WAITING, OK, CHECK, UNREAD = "waiting", "ok", "check", "unread"
# 送られたときの 1 回と、翌日からの 3 回
MAX_READS = 4

RETAKE, SEPARATE, CANCEL = "レシート 撮り直し", "レシート 別の買い物", "レシート 取り消し"
RIGHT, FIX, UNCONFIRMED = "レシート 合っています", "レシート 直す", "レシート 未確認"
DISCARD = "レシート 読めない写真を消す"
LABEL = "レシート 分類"
STATEMENT, NOT_THERE, UNLINK = "レシート 明細", "レシート この中に無い", "レシート 外す"
# 品目の無いレシートの分類を選ぶボタン。ほかの分類も、文で送れば受け取る
LABEL_CHOICES = (
    "外食", "食料品", "日用品", "衣服", "医療費", "交通費",
    "その他趣味・娯楽", "その他交際費", "その他特別な支出",
)  # fmt: skip

LATER = "いまは読み取れないので、写真だけ保存しました。明日以降に読み取って、結果を知らせます。"
GAVE_UP = (
    "保存していたレシートの写真を、何度か試しましたが読み取れませんでした。"
    f"品目を残したいときは、もう一度撮って送ってください。写真が要らなければ「{DISCARD}」と送ってください。"
)
NOT_RECEIPT = "レシートの写真ではないようなので、保存しませんでした。"


@dataclass(frozen=True)
class Reply:
    text: str
    quick_replies: tuple[str, ...] = ()


def describe(receipt: Receipt) -> str:
    """「◯◯スーパー 12/20 4,820円」。"""
    parts = [receipt.store or "(店名不明)"]
    if receipt.purchased_on:
        parts.append(f"{receipt.purchased_on:%-m/%-d}")
    if receipt.total is not None:
        parts.append(f"{int(receipt.total):,}円")
    return " ".join(parts)


def ask_if_retake(receipt: Receipt, old: Receipt) -> Reply:
    """読み取りの順は前後するので、どのレシートへの答えかがわかるように、ボタンに番号を付ける。"""
    return Reply(
        f"同じ買い物のレシートがもうあります ({describe(old)})。撮り直しですか?\n"
        f"「{RETAKE}」なら前の 1 枚を消します。同じ店で続けて買ったなら「{SEPARATE}」と送ってください。",
        (f"{RETAKE} {receipt.id}", f"{SEPARATE} {receipt.id}"),
    )


async def read_receipt(
    session: AsyncSession, receipt: Receipt, reader: ReceiptReader, *, today: date
) -> Reply | None:
    """読み取りを待つ間に取り消されていれば None。"""
    receipt_id, image_name = receipt.id, receipt.image_name
    receipt.read_count += 1
    receipt.last_read_on = today
    # LLM を待つ間、DB のロックを持たない
    await session.commit()
    error: Exception | None = None
    read: ReadReceipt | None = None
    try:
        read = await reader.read(await asyncio.to_thread(store.load, image_name))
    except (ReadError, OSError) as e:
        logger.warning("receipt was not read: %s", e if isinstance(e, ReadError) else type(e).__name__)
        error = e

    current = await session.get(Receipt, receipt_id, populate_existing=True)
    if current is None:
        return None
    if error is not None:
        return await _failed(session, current)
    if read is None:
        await remove(session, current)
        return Reply(NOT_RECEIPT)
    return await _apply(session, current, read, today)


async def _failed(session: AsyncSession, receipt: Receipt) -> Reply | None:
    if receipt.read_count >= MAX_READS:
        receipt.status = UNREAD
        await session.commit()
        return Reply(GAVE_UP, (DISCARD,))
    # 読み直しが続けて失敗しても、毎日は知らせない
    return Reply(LATER) if receipt.read_count == 1 else None


async def _apply(session: AsyncSession, receipt: Receipt, raw: ReadReceipt, today: date) -> Reply:
    learned = await apply_learned(session, receipt.household_id, raw)
    read = learned.read
    found = problems(read, today)
    receipt.status = CHECK if found else OK
    await save(session, receipt, read)
    old = await mark_duplicate(session, receipt)
    await session.commit()

    notes = [note] if (note := await match_note(session, receipt)) else []
    if learned.is_store_changed:
        notes.append("前に直した店名を使いました。")
    if learned.positions:
        notes.append(f"前に直した内容を使った品: {'、'.join(map(str, learned.positions))}")
    shown = show_receipt(receipt, read, found, f"{describe(receipt)}、{len(read.items)}品 を保存しました。", notes)
    others = [
        r for r in await unconfirmed_receipts(session, receipt.household_id, receipt.sent_by) if r.id != receipt.id
    ]
    if others:
        text = f"{shown.text}\n\nほかに、確かめていないレシートが {len(others)}枚 あります (「{UNCONFIRMED}」で順に見る)。"
        shown = Reply(text, (*shown.quick_replies, UNCONFIRMED))
    return with_retake_question(shown, receipt, old)


def with_retake_question(shown: Reply, receipt: Receipt, old: Receipt | None) -> Reply:
    if old is None:
        return shown
    asked = ask_if_retake(receipt, old)
    return Reply(f"{shown.text}\n\n{asked.text}", asked.quick_replies)


def label_buttons(receipt: Receipt) -> tuple[str, ...]:
    return tuple(f"{LABEL} {receipt.id} {word}" for word in LABEL_CHOICES)


def show_receipt(
    receipt: Receipt, read: ReadReceipt, found: tuple[str, ...], title: str, notes: Sequence[str] = ()
) -> Reply:
    """中身と、確かめが必要な理由。found は problems() の結果。"""
    lines = [title, "", show(read), *notes, ""]
    if found == (NO_ITEMS,):
        lines += [f"{NO_ITEMS}。", "下のボタンから、分類を 1 つ選んでください。"]
    elif found:
        lines += [
            "確かめが必要なため、内訳には使いません。",
            *(f"・{p}" for p in found),
            f"「{FIX}」で違うところを直すか、レシート全体が写るように、もう一度撮って送ってください。",
        ]
    else:
        lines.append(f"違うところがあれば「{FIX}」、無ければ「{RIGHT}」と送ってください。")
    buttons = [f"{FIX} {receipt.id}"]
    if not problems(replace(read, is_cut_off=False), receipt.last_read_on):
        buttons.insert(0, f"{RIGHT} {receipt.id}")
    if needs_label(read):
        buttons = [*label_buttons(receipt), *buttons]
    return Reply("\n".join(lines), tuple(buttons))


async def mark_duplicate(session: AsyncSession, receipt: Receipt) -> Receipt | None:
    """commit は呼び出し側で行う。"""
    old = await _same_purchase(session, receipt)
    receipt.duplicate_of = old.id if old else None
    return old


async def _same_purchase(session: AsyncSession, receipt: Receipt) -> Receipt | None:
    """店・日時が同じで、合計も同じか、どちらかが読み違えているもの。"""
    if not receipt.store or receipt.purchased_on is None:
        return None
    for other in await same_purchases(session, receipt):
        if other.duplicate_of == receipt.id:  # 互いを指すと、どちらも使われなくなる
            continue
        if other.total == receipt.total or CHECK in (other.status, receipt.status):
            return other
    return None


async def remove(session: AsyncSession, receipt: Receipt) -> None:
    """写真ごと消す。"""
    image_name = receipt.image_name
    await delete_receipt(session, receipt)
    await session.commit()
    if image_name:
        store.discard(image_name)
