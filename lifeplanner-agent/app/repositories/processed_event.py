"""処理済みの LINE Webhook イベントの記録 (二重処理の防止)。"""

from __future__ import annotations

from datetime import datetime

from models.db import ProcessedEvent
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


async def claim_event(session: AsyncSession, event_id: str) -> bool:
    """初めて見るイベントなら記録して True。すでに記録があれば False。"""
    session.add(ProcessedEvent(event_id=event_id))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return False
    return True


async def purge_processed_events(session: AsyncSession, before: datetime) -> int:
    result = await session.execute(
        delete(ProcessedEvent).where(ProcessedEvent.processed_at < before)
    )
    await session.commit()
    return result.rowcount or 0
