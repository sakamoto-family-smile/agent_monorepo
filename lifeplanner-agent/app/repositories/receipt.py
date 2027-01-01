"""レシート (receipts / receipt_items) の読み書き。commit は呼び出し側で行う (新しい写真の登録だけは、ここで行う)。"""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime
from itertools import batched

from models.db import Receipt, ReceiptItem, Transaction
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

# SQLite の 1 文あたりの変数の上限に当たらない数
_CHUNK = 500


async def add_receipt(session: AsyncSession, receipt: Receipt) -> bool:
    """同じ写真がすでにあれば False。"""
    session.add(receipt)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return False
    return True


async def find_by_image(session: AsyncSession, household_id: str, sha256: str) -> Receipt | None:
    return await session.scalar(
        select(Receipt).where(Receipt.household_id == household_id, Receipt.image_sha256 == sha256)
    )


async def count_since(session: AsyncSession, household_id: str, since: datetime) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(Receipt)
        .where(Receipt.household_id == household_id, Receipt.created_at >= since)
    )


async def items_of(session: AsyncSession, receipt_id: int) -> list[ReceiptItem]:
    return list(
        await session.scalars(
            select(ReceiptItem).where(ReceiptItem.receipt_id == receipt_id).order_by(ReceiptItem.position)
        )
    )


async def items_of_many(session: AsyncSession, receipt_ids: Collection[int]) -> dict[int, list[ReceiptItem]]:
    found: dict[int, list[ReceiptItem]] = {}
    for ids in batched(receipt_ids, _CHUNK):
        rows = await session.scalars(
            select(ReceiptItem).where(ReceiptItem.receipt_id.in_(ids)).order_by(ReceiptItem.position)
        )
        for row in rows:
            found.setdefault(row.receipt_id, []).append(row)
    return found


async def replace_items(session: AsyncSession, receipt_id: int, items: list[ReceiptItem]) -> None:
    await session.execute(delete(ReceiptItem).where(ReceiptItem.receipt_id == receipt_id))
    session.add_all(items)


async def fixed_receipts(
    session: AsyncSession, household_id: str, *, before_id: int | None = None, limit: int = 200
) -> list[Receipt]:
    """人が直したもの。新しい順。"""
    query = select(Receipt).where(Receipt.household_id == household_id, Receipt.original.is_not(None))
    if before_id is not None:
        query = query.where(Receipt.id < before_id)
    return list(await session.scalars(query.order_by(Receipt.id.desc()).limit(limit)))


async def doubtful_receipts(session: AsyncSession, household_id: str) -> list[Receipt]:
    """要確認のもの。新しい順。"""
    return list(
        await session.scalars(
            select(Receipt)
            .where(Receipt.household_id == household_id, Receipt.status == "check")
            .order_by(Receipt.id.desc())
        )
    )


async def confirmed_receipts(session: AsyncSession) -> list[Receipt]:
    """人が正しいと言ったもの。新しい順。"""
    return list(
        await session.scalars(
            select(Receipt).where(Receipt.confirmed_at.is_not(None)).order_by(Receipt.id.desc())
        )
    )


async def unconfirmed_receipts(session: AsyncSession, household_id: str, line_user_id: str) -> list[Receipt]:
    """読み取れたが、送った人がまだ「合っています」と答えていないもの。古い順。"""
    return list(
        await session.scalars(
            select(Receipt)
            .where(
                Receipt.household_id == household_id,
                Receipt.sent_by == line_user_id,
                Receipt.status.in_(("ok", "check")),
                Receipt.confirmed_at.is_(None),
            )
            .order_by(Receipt.id)
        )
    )


async def being_fixed(
    session: AsyncSession, household_id: str, line_user_id: str, *, since: datetime
) -> Receipt | None:
    """直しを受け付けているもの。いくつかあれば、最後に触ったもの。"""
    return await session.scalar(
        select(Receipt)
        .where(
            Receipt.household_id == household_id,
            Receipt.sent_by == line_user_id,
            Receipt.fix_opened_at >= since,
        )
        .order_by(Receipt.fix_opened_at.desc())
        .limit(1)
    )


async def same_purchases(session: AsyncSession, receipt: Receipt) -> list[Receipt]:
    """同じ店・同じ日・同じ時刻の、ほかのレシート。新しい順。"""
    return list(
        await session.scalars(
            select(Receipt)
            .where(
                Receipt.household_id == receipt.household_id,
                Receipt.id != receipt.id,
                Receipt.store == receipt.store,
                Receipt.purchased_on == receipt.purchased_on,
                Receipt.purchased_time == receipt.purchased_time,
            )
            .order_by(Receipt.id.desc())
        )
    )


async def latest_sent(
    session: AsyncSession, household_id: str, line_user_id: str, *, since: datetime
) -> Receipt | None:
    return await session.scalar(
        select(Receipt)
        .where(
            Receipt.household_id == household_id,
            Receipt.sent_by == line_user_id,
            Receipt.created_at >= since,
        )
        .order_by(Receipt.id.desc())
        .limit(1)
    )


async def unsure_receipts(session: AsyncSession, household_id: str, line_user_id: str) -> list[Receipt]:
    """撮り直しかを聞いて、まだ答えの無いもの。新しい順。"""
    return list(
        await session.scalars(
            select(Receipt)
            .where(
                Receipt.household_id == household_id,
                Receipt.sent_by == line_user_id,
                Receipt.duplicate_of.is_not(None),
            )
            .order_by(Receipt.id.desc())
        )
    )


async def unread_receipts(session: AsyncSession, household_id: str, line_user_id: str) -> list[Receipt]:
    """読み直しても読めなかったもの。"""
    return list(
        await session.scalars(
            select(Receipt).where(
                Receipt.household_id == household_id,
                Receipt.sent_by == line_user_id,
                Receipt.status == "unread",
            )
        )
    )


async def receipts_to_match(session: AsyncSession, household_id: str) -> list[Receipt]:
    """明細につながっているか、これからつなげるもの。古い順。"""
    return list(
        await session.scalars(
            select(Receipt)
            .where(
                Receipt.household_id == household_id,
                or_(Receipt.status == "ok", Receipt.transaction_source_id.is_not(None)),
            )
            .order_by(Receipt.id)
            .execution_options(populate_existing=True)
        )
    )


async def transactions_for_receipts(
    session: AsyncSession,
    household_id: str,
    *,
    source_ids: Collection[str],
    amounts: Collection[int],
    start: date | None,
) -> list[Transaction]:
    """つながっている明細 (取り消し済みも) と、金額が同じ start 以後の支出。"""
    wanted = [Transaction.source_id.in_(ids) for ids in batched(source_ids, _CHUNK)]
    if start is not None:
        wanted += [
            and_(Transaction.date >= start, Transaction.amount.in_([-a for a in part]))
            for part in batched(amounts, _CHUNK)
        ]
    found: dict[int, Transaction] = {}
    for condition in wanted:
        rows = await session.scalars(
            select(Transaction)
            .where(Transaction.household_id == household_id, condition)
            .execution_options(populate_existing=True)
        )
        found |= {row.id: row for row in rows}
    return list(found.values())


async def next_waiting(session: AsyncSession, today: date) -> Receipt | None:
    """今日まだ読んでいない、読み取り待ちの 1 枚。"""
    return await session.scalar(
        select(Receipt)
        .where(
            Receipt.status == "waiting", Receipt.last_read_on < today, Receipt.image_name.is_not(None)
        )
        .order_by(Receipt.id)
        .limit(1)
    )


async def delete_receipt(session: AsyncSession, receipt: Receipt) -> None:
    """SQLite では外部キーの連鎖が効かないので、品目も消す。"""
    await session.execute(delete(ReceiptItem).where(ReceiptItem.receipt_id == receipt.id))
    await session.execute(update(Receipt).where(Receipt.duplicate_of == receipt.id).values(duplicate_of=None))
    await session.delete(receipt)


async def forget_images(session: AsyncSession, before: datetime) -> None:
    """期限の過ぎた写真の名前を消す。品目は残す。"""
    await session.execute(
        update(Receipt)
        .where(Receipt.created_at < before, Receipt.image_name.is_not(None))
        .values(image_name=None)
        .execution_options(synchronize_session=False)
    )
