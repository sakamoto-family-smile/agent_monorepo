"""LINE での会話 (conversation_messages) の読み書き。"""

from __future__ import annotations

from datetime import datetime

from models.db import ConversationMessage
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession


async def add_exchange(
    session: AsyncSession,
    *,
    household_id: str,
    line_user_id: str,
    question: str,
    answer: str,
    now: datetime,
) -> None:
    """質問と答えを 1 往復として残す。"""
    session.add_all(
        ConversationMessage(
            household_id=household_id,
            line_user_id=line_user_id,
            role=role,
            content=content,
            created_at=now,
        )
        for role, content in (("user", question), ("assistant", answer))
    )
    await session.flush()


async def recent_messages(
    session: AsyncSession,
    *,
    household_id: str,
    line_user_id: str,
    since: datetime,
    limit: int,
) -> list[ConversationMessage]:
    """since 以降の新しいほうから limit 件を、古い順で返す。"""
    result = await session.scalars(
        select(ConversationMessage)
        .where(
            ConversationMessage.household_id == household_id,
            ConversationMessage.line_user_id == line_user_id,
            ConversationMessage.created_at >= since,
        )
        .order_by(ConversationMessage.id.desc())
        .limit(limit)
    )
    return list(result)[::-1]


async def purge_conversations(session: AsyncSession, before: datetime) -> int:
    result = await session.execute(
        delete(ConversationMessage)
        .where(ConversationMessage.created_at < before)
        # SQLite から読んだ時刻には時間帯が無く、Python 側で比べると例外になる
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount or 0
