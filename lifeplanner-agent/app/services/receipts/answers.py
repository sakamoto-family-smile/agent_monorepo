"""レシートについての、決まった言葉の返事 (取り消し・撮り直し・別の買い物・読めない写真を消す)。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from models.db import Receipt
from repositories.receipt import latest_sent, unread_receipts, unsure_receipts
from services.receipts.reading import (
    CANCEL,
    DISCARD,
    RETAKE,
    SEPARATE,
    Reply,
    ask_if_retake,
    describe,
    remove,
)
from sqlalchemy.ext.asyncio import AsyncSession

CANCEL_WITHIN = timedelta(days=1)

_PATTERNS = {
    CANCEL: re.compile(r"レシート\s*取り?消し?"),
    DISCARD: re.compile(r"レシート\s*読めない写真を消す"),
    RETAKE: re.compile(r"レシート\s*撮り?直し(?:\s*(\d{1,9}))?"),
    SEPARATE: re.compile(r"レシート\s*別の買い物(?:\s*(\d{1,9}))?"),
}


@dataclass(frozen=True)
class Answer:
    kind: str
    receipt_id: int | None = None  # ボタンに付けた番号。手で打った文には無い


def parse_answer(text: str) -> Answer | None:
    for kind, pattern in _PATTERNS.items():
        if found := pattern.fullmatch(text.strip()):
            number = found[1] if pattern.groups else None
            return Answer(kind, int(number) if number else None)
    return None


async def answer_text(
    session: AsyncSession, household_id: str, line_user_id: str, answer: Answer
) -> Reply:
    if answer.kind == CANCEL:
        return await _cancel(session, household_id, line_user_id)
    if answer.kind == DISCARD:
        return await _discard_unread(session, household_id, line_user_id)
    return await _settle(session, household_id, line_user_id, answer)


async def _cancel(session: AsyncSession, household_id: str, line_user_id: str) -> Reply:
    since = datetime.now(UTC) - CANCEL_WITHIN
    receipt = await latest_sent(session, household_id, line_user_id, since=since)
    if receipt is None:
        return Reply("この 1 日に送られたレシートはありません。")
    text = f"{describe(receipt)} のレシートを、写真ごと消しました。"
    await remove(session, receipt)
    return Reply(text)


async def _discard_unread(session: AsyncSession, household_id: str, line_user_id: str) -> Reply:
    receipts = await unread_receipts(session, household_id, line_user_id)
    for receipt in receipts:
        await remove(session, receipt)
    return Reply(f"読めなかった写真を {len(receipts)} 枚消しました。" if receipts else "読めなかった写真はありません。")


async def _ask_next(session: AsyncSession, receipts: list[Receipt]) -> Reply | None:
    """まとめて送られて、まだ答えの無いものがあれば聞く。"""
    if not receipts:
        return None
    old = await session.get(Receipt, receipts[0].duplicate_of)
    if old is None:
        return None
    asked = ask_if_retake(receipts[0], old)
    return Reply(f"{describe(receipts[0])} についてです。{asked.text}", asked.quick_replies)


async def _settle(session: AsyncSession, household_id: str, line_user_id: str, answer: Answer) -> Reply:
    unsure = await unsure_receipts(session, household_id, line_user_id)
    if answer.receipt_id is None and len(unsure) > 1:  # どれへの答えかわからないまま消さない
        asked = await _ask_next(session, unsure)
        if asked is not None:
            return asked
    receipt = next((r for r in unsure if answer.receipt_id in (None, r.id)), None)
    if receipt is None:
        return Reply("確かめているレシートはありません。")
    is_retake = answer.kind == RETAKE
    old = await session.get(Receipt, receipt.duplicate_of)
    receipt.duplicate_of = None
    await session.commit()
    if is_retake and old is not None:
        await remove(session, old)
    done = f"{describe(receipt)} のレシートを{'新しい 1 枚に替えました' if is_retake else '別の買い物として残しました'}。"
    asked = await _ask_next(session, await unsure_receipts(session, household_id, line_user_id))
    return Reply(f"{done}\n\n次に、{asked.text}", asked.quick_replies) if asked else Reply(done)
