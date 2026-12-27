"""数字だけではわからず、家族に聞いたこと (household_questions) の読み書き。"""

from __future__ import annotations

from datetime import UTC, datetime

from models.db import HouseholdQuestion
from services.analyst.questions import Question
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession


async def list_questions(session: AsyncSession, household_id: str) -> list[HouseholdQuestion]:
    return list(
        await session.scalars(
            select(HouseholdQuestion)
            .where(HouseholdQuestion.household_id == household_id)
            .order_by(HouseholdQuestion.id)
        )
    )


async def latest_asked(
    session: AsyncSession, household_id: str, asked_to: str, *, since: datetime, answered_since: datetime
) -> HouseholdQuestion | None:
    """この人に最後に聞いたこと。答え済みなら、言い直しを受け付ける間 (answered_since 以降) だけ返す。"""
    question = await session.scalar(
        select(HouseholdQuestion)
        .where(
            HouseholdQuestion.household_id == household_id,
            HouseholdQuestion.asked_to == asked_to,
            HouseholdQuestion.asked_at >= since,
        )
        .order_by(HouseholdQuestion.asked_at.desc(), HouseholdQuestion.id.desc())
        .limit(1)
    )
    if question is None or question.answered_at is None:
        return question
    # SQLite から読んだ日時には時間帯が付いていない
    return question if question.answered_at.replace(tzinfo=UTC) >= answered_since else None


async def save_asked(
    session: AsyncSession, question: Question, household_id: str, *, asked_to: str, now: datetime
) -> None:
    """聞いたことを残す。同じことを前に聞いていれば、その行を新しくする (2 人が同時に聞いても 1 行)。"""
    period = question.period
    if period is None:
        raise ValueError("質問に期間がありません")
    asked = {
        "amount": question.amount,
        "deposit_source_id": question.deposit_source_id,
        "text": question.text,
        "period_from": period.start,
        "period_to": period.end,
        "asked_to": asked_to,
        "asked_at": now,
    }
    await session.execute(
        insert(HouseholdQuestion)
        .values(
            household_id=household_id,
            key=question.key,
            kind=question.kind,
            day=question.day,
            asset_type=question.asset_type,
            **asked,
        )
        .on_conflict_do_update(index_elements=["household_id", "key"], set_=asked)
    )


async def save_answer(
    session: AsyncSession, question: HouseholdQuestion, *, meaning: str, note: str, now: datetime
) -> None:
    question.meaning = meaning
    question.note = note
    question.answered_at = now
    await session.flush()
