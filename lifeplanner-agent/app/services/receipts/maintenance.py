"""レシートの定期処理。期限の過ぎた写真を消し、読めなかったものを 1 日 1 回読み直す。"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import config
from repositories.receipt import forget_images, next_waiting
from services import database
from services.line_client import get_line_bot_client
from services.receipts import store
from services.receipts.reader import get_receipt_reader
from services.receipts.reading import read_receipt
from sqlalchemy.ext.asyncio import AsyncSession


async def purge_images(session: AsyncSession, now: datetime) -> None:
    """RECEIPT_ENABLED を false に戻したあとも、残っている写真は期限で消す。"""
    cutoff = now.astimezone(UTC) - timedelta(days=config.settings.receipt_image_keep_days)
    await asyncio.to_thread(store.discard_before, cutoff)
    await forget_images(session, cutoff)


async def retry_one(today: date) -> None:
    """読み取り待ちの 1 枚を読み、結果を送った人に知らせる。"""
    reader = get_receipt_reader()
    if reader is None:
        return
    async with database.session_scope() as session:
        receipt = await next_waiting(session, today)
        if receipt is None:
            return
        line_user_id = receipt.sent_by
        reply = await read_receipt(session, receipt, reader, today=today)
    client = get_line_bot_client()
    if reply is not None and client is not None:
        await client.push_text(
            line_user_id=line_user_id, text=reply.text, quick_replies=reply.quick_replies
        )
