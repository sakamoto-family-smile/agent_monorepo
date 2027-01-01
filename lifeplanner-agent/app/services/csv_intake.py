"""LINE と inbox に来た CSV の受け口。種類を見分けて取り込み、結果を LINE の文にする。"""

from __future__ import annotations

from agents.asset_csv import is_asset_csv
from services.asset_import import format_asset_outcome, import_asset_csv
from services.import_service import import_csv
from services.import_text import format_outcome
from services.receipts.reading import Reply
from services.receipts.statement import after_import
from sqlalchemy.ext.asyncio import AsyncSession


async def receive_csv(
    session: AsyncSession, household_id: str, raw: bytes, *, file_name: str, source: str
) -> Reply:
    """取り込んで commit する。CSV として読めなければ ValueError。"""
    if is_asset_csv(raw):
        return Reply(format_asset_outcome(await import_asset_csv(session, household_id, raw, source=source)))
    outcome = await import_csv(session, household_id, raw, file_name=file_name, source=source)
    return await with_receipts(session, household_id, format_outcome(outcome))


async def with_receipts(session: AsyncSession, household_id: str, text: str) -> Reply:
    """取り込んだ明細にレシートをつなぎ、その結果を取り込みの結果の後ろに付ける。"""
    matched = await after_import(session, household_id)
    return Reply(f"{text}\n\n{matched.text}", matched.quick_replies) if matched else Reply(text)
