"""保存してある写真 1 枚を読み取り、結果を DB に入れて、LINE に送る文を作る。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date

from models.db import Receipt, ReceiptItem
from repositories.receipt import delete_receipt, same_purchases
from services.receipts import store
from services.receipts.parse import ReadReceipt, problems
from services.receipts.reader import ReadError, ReceiptReader
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

WAITING, OK, CHECK, UNREAD = "waiting", "ok", "check", "unread"
# 送られたときの 1 回と、翌日からの 3 回
MAX_READS = 4

RETAKE, SEPARATE, CANCEL = "レシート 撮り直し", "レシート 別の買い物", "レシート 取り消し"
DISCARD = "レシート 読めない写真を消す"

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


async def _apply(session: AsyncSession, receipt: Receipt, read: ReadReceipt, today: date) -> Reply:
    found = problems(read, today)
    receipt.status = CHECK if found else OK
    receipt.store = read.store
    receipt.purchased_on = read.purchased_on
    receipt.purchased_time = read.purchased_time
    receipt.total = read.total
    receipt.tax = read.tax
    receipt.discount = read.discount
    receipt.payments = [{"method": method, "amount": amount} for method, amount in read.payments]
    session.add_all(
        ReceiptItem(
            receipt_id=receipt.id,
            position=n,
            name=item.name,
            quantity=item.quantity,
            amount=item.amount,
            discount=item.discount,
            tax_rate=item.tax_rate,
            category=item.category,
            subcategory=item.subcategory,
            detail=item.detail,
        )
        for n, item in enumerate(read.items, start=1)
    )
    old = await _same_purchase(session, receipt)
    receipt.duplicate_of = old.id if old else None
    await session.commit()

    lines = [f"{describe(receipt)}、{len(read.items)}品 を保存しました。"]
    if found:
        lines += [
            "確かめが必要なため、内訳には使いません。",
            *(f"・{p}" for p in found),
            "レシート全体が写るように、もう一度撮って送ってください。",
        ]
    if old is None:
        return Reply("\n".join(lines))
    asked = ask_if_retake(receipt, old)
    return Reply("\n".join([*lines, "", asked.text]), asked.quick_replies)


async def _same_purchase(session: AsyncSession, receipt: Receipt) -> Receipt | None:
    """店・日時が同じで、合計も同じか、どちらかが読み違えているもの。"""
    if not receipt.store or receipt.purchased_on is None:
        return None
    for other in await same_purchases(session, receipt):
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
