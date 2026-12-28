"""保存したレシートの中身を、読み取りの結果と同じ形で出し入れし、LINE に出す文にする。"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date
from typing import Any

from models.db import Receipt, ReceiptItem
from repositories.receipt import items_of, replace_items
from services.receipts.parse import ReadItem, ReadReceipt
from sqlalchemy.ext.asyncio import AsyncSession

# LINE の 1 通に収まる長さにする
MAX_SHOWN = 80
MAX_SHOWN_NAME = 24


async def load(session: AsyncSession, receipt: Receipt) -> ReadReceipt:
    """写真が切れているかは覚えていないので、いつも切れていない扱い。"""
    return ReadReceipt(
        store=receipt.store,
        purchased_on=receipt.purchased_on,
        purchased_time=receipt.purchased_time,
        total=None if receipt.total is None else int(receipt.total),
        tax=int(receipt.tax),
        discount=int(receipt.discount),
        payments=tuple((p["method"], p["amount"]) for p in receipt.payments),
        items=tuple(
            ReadItem(
                name=row.name,
                amount=int(row.amount),
                quantity=row.quantity,
                discount=int(row.discount),
                tax_rate=row.tax_rate,
                category=row.category,
                subcategory=row.subcategory,
                detail=row.detail,
                position=row.position,
                read_name=row.read_name,
            )
            for row in await items_of(session, receipt.id)
        ),
        is_cut_off=False,
        read_store=receipt.read_store,
    )


async def save(session: AsyncSession, receipt: Receipt, read: ReadReceipt) -> None:
    """commit は呼び出し側で行う。"""
    receipt.store = read.store
    receipt.read_store = read.read_store
    receipt.purchased_on = read.purchased_on
    receipt.purchased_time = read.purchased_time
    receipt.total = read.total
    receipt.tax = read.tax
    receipt.discount = read.discount
    receipt.payments = [{"method": method, "amount": amount} for method, amount in read.payments]
    await replace_items(session, receipt.id, [ReceiptItem(receipt_id=receipt.id, **asdict(i)) for i in read.items])


def dump(read: ReadReceipt) -> dict[str, Any]:
    """直す前の内容として、JSON の列に入れる形。"""
    return asdict(read) | {"purchased_on": read.purchased_on.isoformat() if read.purchased_on else None}


def restore(data: dict[str, Any]) -> ReadReceipt:
    day = data["purchased_on"]
    return ReadReceipt(
        **data
        | {
            "purchased_on": date.fromisoformat(day) if day else None,
            "payments": tuple((method, amount) for method, amount in data["payments"]),
            "items": tuple(ReadItem(**item) for item in data["items"]),
        }
    )


def renumber(read: ReadReceipt) -> ReadReceipt:
    return replace(read, items=tuple(replace(i, position=n) for n, i in enumerate(read.items, start=1)))


def _show_item(item: ReadItem) -> str:
    quantity = f" ×{item.quantity}" if item.quantity > 1 else ""
    discount = f" (値引き {item.discount:,}円)" if item.discount else ""
    label = item.detail or item.subcategory or item.category
    return f"{item.position} {item.name[:MAX_SHOWN_NAME]}{quantity} {item.amount:,}円{discount} [{label}]"


def show(read: ReadReceipt) -> str:
    """品目の番号は、直すときに使う。"""
    lines = [_show_item(i) for i in read.items[:MAX_SHOWN]]
    if len(read.items) > MAX_SHOWN:
        lines.append(f"…ほか {len(read.items) - MAX_SHOWN}品")
    if read.discount:
        lines.append(f"全体の値引き {read.discount:,}円")
    if read.tax:
        lines.append(f"外税 {read.tax:,}円")
    total = "(読めません)" if read.total is None else f"{read.total:,}円"
    if len(read.payments) == 1:
        paid = read.payments[0][0]
    else:
        paid = "、".join(f"{method} {amount:,}円" for method, amount in read.payments)
    lines.append(f"合計 {total}{f' ({paid})' if paid else ''}")
    return "\n".join(lines)
