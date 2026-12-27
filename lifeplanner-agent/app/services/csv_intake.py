"""LINE と inbox に来た CSV の受け口。種類を見分けて取り込み、結果を LINE の文にする。"""

from __future__ import annotations

from agents.asset_csv import is_asset_csv
from services.asset_import import format_asset_outcome, import_asset_csv
from services.import_service import import_csv
from services.import_text import format_outcome
from sqlalchemy.ext.asyncio import AsyncSession


async def receive_csv(
    session: AsyncSession, household_id: str, raw: bytes, *, file_name: str, source: str
) -> str:
    """取り込んで commit する。CSV として読めなければ ValueError。"""
    if is_asset_csv(raw):
        return format_asset_outcome(await import_asset_csv(session, household_id, raw, source=source))
    return format_outcome(
        await import_csv(session, household_id, raw, file_name=file_name, source=source)
    )
