"""レシートについての、決まった言葉の返事 (取り消し・撮り直し・合っています・直すなど) と、直しの受け付け。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from models.db import Receipt
from repositories.receipt import being_fixed, latest_sent, unconfirmed_receipts, unread_receipts, unsure_receipts
from services.receipts import statement
from services.receipts.content import dump, load, restore, save, show
from services.receipts.fixes import HOW_TO_FIX, FixError, apply_fixes, parse_fixes
from services.receipts.matching import match_note, rematch
from services.receipts.parse import CUT_OFF, needs_label, problems
from services.receipts.reading import (
    CANCEL,
    CHECK,
    DISCARD,
    FIX,
    LABEL,
    NOT_THERE,
    OK,
    RETAKE,
    RIGHT,
    SEPARATE,
    STATEMENT,
    UNCONFIRMED,
    UNLINK,
    Reply,
    ask_if_retake,
    describe,
    label_buttons,
    mark_duplicate,
    remove,
    show_receipt,
    with_retake_question,
)
from sqlalchemy.ext.asyncio import AsyncSession

CANCEL_WITHIN = timedelta(days=1)
# 「直す」のあと、続けて送られた文を直しとして受け取る時間
FIX_WITHIN = timedelta(hours=1)
NOTHING_TO_FIX = "確かめられるレシートはありません。"
ALL_CONFIRMED = "確かめていないレシートはありません。"
MAX_LISTED = 10

_PATTERNS = {
    CANCEL: re.compile(r"レシート\s*取り?消し?"),
    DISCARD: re.compile(r"レシート\s*読めない写真を消す"),
    RETAKE: re.compile(r"レシート\s*撮り?直し(?:\s*(\d{1,9}))?"),
    SEPARATE: re.compile(r"レシート\s*別の買い物(?:\s*(\d{1,9}))?"),
    RIGHT: re.compile(r"レシート\s*合って(?:い?ます|る)(?:\s*(\d{1,9}))?"),
    FIX: re.compile(r"レシート\s*直す(?:\s*(\d{1,9}))?"),
    UNCONFIRMED: re.compile(r"レシート\s*未確認(?:\s*(\d{1,9}))?"),
    LABEL: re.compile(r"レシート\s*分類\s*(\d{1,9})\s+(\S.{0,20})"),
    STATEMENT: re.compile(r"レシート\s*明細(?:\s*(\d{1,9})-(\d{1,3}))?"),
    NOT_THERE: re.compile(r"レシート\s*この中に(?:無|な)い\s*(\d{1,9})-(\d{1,3})"),
    UNLINK: re.compile(r"レシート\s*外す\s*(\d{1,9})"),
}


@dataclass(frozen=True)
class Answer:
    kind: str
    receipt_id: int | None = None  # ボタンに付けた番号。手で打った文には無い
    choice: str = ""  # 分類の言葉か、明細の番号


def parse_answer(text: str) -> Answer | None:
    for kind, pattern in _PATTERNS.items():
        if found := pattern.fullmatch(text.strip()):
            number, choice = (*found.groups(), None, None)[:2]
            return Answer(kind, int(number) if number else None, choice or "")
    return None


async def answer_text(
    session: AsyncSession, household_id: str, line_user_id: str, answer: Answer
) -> Reply:
    if answer.kind == CANCEL:
        return await _cancel(session, household_id, line_user_id)
    if answer.kind == DISCARD:
        return await _discard_unread(session, household_id, line_user_id)
    if answer.kind == UNCONFIRMED:
        return await _show_unconfirmed(session, household_id, line_user_id, answer.receipt_id)
    if answer.kind == STATEMENT:
        if answer.receipt_id is None:
            return await statement.overview(session, household_id)
        return await statement.choose(session, household_id, answer.receipt_id, int(answer.choice))
    if answer.kind == NOT_THERE:
        return await statement.not_there(session, household_id, answer.receipt_id, int(answer.choice))
    if answer.kind == UNLINK:
        return await statement.take_off(session, household_id, answer.receipt_id)
    if answer.kind == LABEL:
        return await _label(session, household_id, line_user_id, answer)
    if answer.kind in (RIGHT, FIX):
        receipt = await _readable(session, household_id, line_user_id, answer.receipt_id)
        if receipt is None:
            return Reply(NOTHING_TO_FIX)
        return await (_confirm if answer.kind == RIGHT else _open)(session, receipt)
    return await _settle(session, household_id, line_user_id, answer)


async def fix_text(session: AsyncSession, household_id: str, line_user_id: str, text: str) -> Reply | None:
    """直しを受け付けていない・直しでない文なら None。"""
    receipt = await being_fixed(session, household_id, line_user_id, since=datetime.now(UTC) - FIX_WITHIN)
    if receipt is None:
        return None
    try:
        return await _fix(session, receipt, text)
    except FixError as e:
        return Reply(f"{e}\n\n{HOW_TO_FIX}\n\n終わるときは「{RIGHT}」と送ってください。", (f"{RIGHT} {receipt.id}",))


async def _label(session: AsyncSession, household_id: str, line_user_id: str, answer: Answer) -> Reply:
    """品目の無いレシートの、分類のボタン。"""
    receipt = await _readable(session, household_id, line_user_id, answer.receipt_id)
    if receipt is None:
        return Reply(NOTHING_TO_FIX)
    if not needs_label(read := await load(session, receipt)):
        return Reply(f"{describe(receipt)} の分類は決まっています。変えるときは「{FIX} {receipt.id}」と送ってください。")
    try:
        fixed = await _fix(session, receipt, f"{read.items[0].position} 分類 {answer.choice}")
    except FixError:
        fixed = None
    return fixed or Reply(f"「{answer.choice}」という分類はありません。ボタンから選んでください。", label_buttons(receipt))


async def _fix(session: AsyncSession, receipt: Receipt, text: str) -> Reply | None:
    """直しでない文なら None。読めない・当てられないなら FixError で、何も変えない。"""
    now, today = datetime.now(UTC), date.today()
    before = await load(session, receipt)
    original = restore(receipt.original) if receipt.original else before
    fixes = parse_fixes(text, today)
    if fixes is None:
        return None
    last = max((i.position for i in (*original.items, *before.items)), default=0)
    read = apply_fixes(before, fixes, last)
    found = problems(read, today)
    receipt.original = dump(original)
    receipt.status = CHECK if found else OK
    receipt.fix_opened_at, receipt.confirmed_at = now, None
    await save(session, receipt, read)
    old = None
    if (before.store, before.purchased_on, before.total) != (read.store, read.purchased_on, read.total):
        old = await mark_duplicate(session, receipt)
    await session.commit()
    note = await match_note(session, receipt)
    shown = show_receipt(receipt, read, found, f"{describe(receipt)} を直しました。", [note] if note else [])
    return with_retake_question(shown, receipt, old)


async def _readable(
    session: AsyncSession, household_id: str, line_user_id: str, receipt_id: int | None
) -> Receipt | None:
    """自分が送って、読み取りが済んでいるもの。番号が無ければ直前の 1 枚。"""
    if receipt_id is None:
        since = datetime.now(UTC) - CANCEL_WITHIN
        receipt = await latest_sent(session, household_id, line_user_id, since=since)
    else:
        receipt = await session.get(Receipt, receipt_id)
    if receipt is None or (receipt.household_id, receipt.sent_by) != (household_id, line_user_id):
        return None
    return receipt if receipt.status in (OK, CHECK) else None


async def _open(session: AsyncSession, receipt: Receipt) -> Reply:
    receipt.fix_opened_at = datetime.now(UTC)
    await session.commit()
    read = await load(session, receipt)
    return Reply(f"{describe(receipt)}\n{show(read)}\n\n{HOW_TO_FIX}")


async def _confirm(session: AsyncSession, receipt: Receipt) -> Reply:
    read = await load(session, receipt)
    found = problems(read, receipt.last_read_on)
    if found:
        reasons = "\n".join(f"・{p}" for p in found)
        return Reply(f"まだ確かめが必要です。\n{reasons}\n「{FIX}」で直してください。", (f"{FIX} {receipt.id}",))
    receipt.status = OK
    receipt.confirmed_at = datetime.now(UTC)
    receipt.fix_opened_at = None
    await session.commit()
    done = f"ありがとうございます。{describe(receipt)} を確かめ済みにしました。"
    await rematch(session, receipt.household_id)
    left = await unconfirmed_receipts(session, receipt.household_id, receipt.sent_by)
    if not left:  # 読み取りの確かめが済んでから、明細のことを聞く
        question = await statement.next_question(session, receipt.household_id)
        return Reply(f"{done}\n\n{question.text}", question.quick_replies) if question else Reply(done)
    shown = await _show_one(session, left, _next_of(left, receipt.id))
    return Reply(f"{done}\n\n確かめていないレシートは、あと {len(left)}枚 です。\n{shown.text}", shown.quick_replies)


async def _show_unconfirmed(
    session: AsyncSession, household_id: str, line_user_id: str, receipt_id: int | None
) -> Reply:
    """番号が無ければ、一覧と、いちばん古いもの。"""
    left = await unconfirmed_receipts(session, household_id, line_user_id)
    if not left:
        return Reply(ALL_CONFIRMED)
    if receipt_id is not None:
        return await _show_one(session, left, next((r for r in left if r.id == receipt_id), left[0]))
    shown = await _show_one(session, left, left[0])
    listed = [f"・{r.id} 番 {describe(r)}{' (要確認)' if r.status == CHECK else ''}" for r in left[:MAX_LISTED]]
    if len(left) > MAX_LISTED:
        listed.append(f"…ほか {len(left) - MAX_LISTED}枚")
    head = "\n".join([f"確かめていないレシートが {len(left)}枚 あります。", *listed])
    return Reply(f"{head}\n\n{shown.text}", shown.quick_replies)


def _next_of(left: list[Receipt], receipt_id: int) -> Receipt:
    """古い順に回す。最後まで行ったら最初に戻る。"""
    return next((r for r in left if r.id > receipt_id), left[0])


async def _show_one(session: AsyncSession, left: list[Receipt], receipt: Receipt) -> Reply:
    read = await load(session, receipt)
    found = problems(read, receipt.last_read_on)
    if receipt.status == CHECK and not found:  # 切れていることは中身に残らない
        found = (CUT_OFF,)
    shown = show_receipt(receipt, read, found, f"【{receipt.id} 番】{describe(receipt)}")
    old = await session.get(Receipt, receipt.duplicate_of) if receipt.duplicate_of else None
    shown = with_retake_question(shown, receipt, old)
    following = _next_of(left, receipt.id)
    if following is receipt:
        return shown
    return Reply(shown.text, (*shown.quick_replies, f"{UNCONFIRMED} {following.id}"))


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
    await rematch(session, household_id)
    done = f"{describe(receipt)} のレシートを{'新しい 1 枚に替えました' if is_retake else '別の買い物として残しました'}。"
    asked = await _ask_next(session, await unsure_receipts(session, household_id, line_user_id))
    return Reply(f"{done}\n\n次に、{asked.text}", asked.quick_replies) if asked else Reply(done)
