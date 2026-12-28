"""レシート (receipts / receipt_items) の読み書き。commit は呼び出し側で行う (新しい写真の登録だけは、ここで行う)。"""

from __future__ import annotations

from datetime import date, datetime

from models.db import Receipt, ReceiptItem
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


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
