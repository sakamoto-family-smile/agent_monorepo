"""資産の推移 (asset_history) の読み書き。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from models.db import AssetHistory
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

History = dict[date, dict[str, int]]  # 日付 (古い順) → 資産の種類 → 円


async def load_history(session: AsyncSession, household_id: str) -> History:
    rows = await session.execute(
        select(AssetHistory.date, AssetHistory.asset_type, AssetHistory.amount)
        .where(AssetHistory.household_id == household_id)
        .order_by(AssetHistory.date, AssetHistory.id)
    )
    history: History = {}
    for day, asset_type, amount in rows:
        history.setdefault(day, {})[asset_type] = int(amount)
    return history


async def replace_days(session: AsyncSession, household_id: str, days: History) -> None:
    """その日の行を丸ごと入れ替える (無くなった種類の列を残さない)。"""
    for day in days:
        await session.execute(
            delete(AssetHistory).where(
                AssetHistory.household_id == household_id, AssetHistory.date == day
            )
        )
    session.add_all(_rows(household_id, days))
    await session.flush()


def _rows(household_id: str, days: History) -> Iterable[AssetHistory]:
    for day, amounts in days.items():
        for asset_type, amount in amounts.items():
            yield AssetHistory(
                household_id=household_id, date=day, asset_type=asset_type, amount=amount
            )
