"""取り込み忘れの通知。最後の取り込みから STALE_NOTICE_DAYS 日たったら 1 回だけ知らせる。"""

from __future__ import annotations

from datetime import datetime, timedelta

import config
from repositories.import_batch import last_applied
from services import database
from services.line_push import push_to_household
from utils.time import as_utc


async def notice_if_stale(now: datetime) -> bool:
    """知らせたら True。まだ一度も取り込んでいないときは知らせない。"""
    days = config.settings.stale_notice_days
    if days <= 0:
        return False
    async with database.session_scope() as session:
        batch = await last_applied(session, config.settings.line_household_id)
        if batch is None or batch.stale_notified_at is not None:
            return False
        elapsed = now - as_utc(batch.created_at)
        if elapsed < timedelta(days=days):
            return False
        sent = await push_to_household(
            f"家計データの最後の取り込みから {elapsed.days} 日たちました。\n"
            "マネーフォワード ME の CSV を送ってください。"
        )
        if sent == 0:
            return False
        batch.stale_notified_at = now
        await session.commit()
    return True
