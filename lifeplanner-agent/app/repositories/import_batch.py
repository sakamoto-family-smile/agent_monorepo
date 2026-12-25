"""取り込み履歴 (import_batches) の読み書き。"""

from __future__ import annotations

from models.db import ImportBatch
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

APPLIED = "applied"
HELD = "held"
DISCARDED = "discarded"


async def last_applied(
    session: AsyncSession, household_id: str | None = None
) -> ImportBatch | None:
    """最後に反映した取り込み。household_id を省くと全世帯から探す。"""
    query = select(ImportBatch).where(ImportBatch.status == APPLIED)
    if household_id is not None:
        query = query.where(ImportBatch.household_id == household_id)
    return await session.scalar(query.order_by(ImportBatch.id.desc()).limit(1))


async def list_by_status(
    session: AsyncSession, household_id: str, status: str
) -> list[ImportBatch]:
    """新しい順。"""
    result = await session.scalars(
        select(ImportBatch)
        .where(ImportBatch.household_id == household_id, ImportBatch.status == status)
        .order_by(ImportBatch.id.desc())
    )
    return list(result)
