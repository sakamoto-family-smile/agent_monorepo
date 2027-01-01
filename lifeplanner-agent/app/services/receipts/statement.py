"""レシートと明細のつながりについて、LINE に出す文と、その答えの受け付け。

家計は家族で 1 つなので、だれが送ったレシートでも、許可された人なら答えられる。
"""

from __future__ import annotations

import logging
from datetime import date

import config
from models.db import Receipt, Transaction
from services.receipts.matching import (
    USER,
    Board,
    Link,
    Result,
    is_missing,
    link,
    load_board,
    lock,
    rematch,
    row_text,
    unlink,
)
from services.receipts.reading import NOT_THERE, STATEMENT, UNLINK, Reply, describe
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_CHOICES = 9
MAX_LISTED = 10
NO_RECEIPT = "そのレシートは見つかりません。"
OUTDATED = "その明細は、もう選べません。"


def _listed(lines: list[str]) -> list[str]:
    rest = len(lines) - MAX_LISTED
    return lines[:MAX_LISTED] + ([f"…ほか {rest}枚"] if rest > 0 else [])


def _join(*replies: Reply | None) -> Reply:
    """文をつなぐ。ボタンは最後に付いているものを使う。"""
    found = [r for r in replies if r is not None and r.text]
    buttons = next((r.quick_replies for r in reversed(found) if r.quick_replies), ())
    return Reply("\n\n".join(r.text for r in found), buttons)


def _linked_text(links: tuple[Link, ...]) -> str:
    lines = [f"・{x.receipt.id} 番 {describe(x.receipt)}\n  → {row_text(x.transaction)}" for x in links]
    return "\n".join(
        [f"レシート {len(links)}枚 を明細とつなぎました。", *_listed(lines), f"違うものは「{UNLINK} 番号」で外せます。"]
    )


def _report(result: Result) -> Reply | None:
    parts = []
    if result.linked:
        parts.append(_linked_text(result.linked))
    if result.dropped:
        parts.append(f"明細が変わったため、レシート {result.dropped}枚 のつながりを外しました。")
    return Reply("\n\n".join(parts)) if parts else None


async def next_question(session: AsyncSession, household_id: str) -> Reply | None:
    """決めきれないもののうち、いちばん古い 1 枚について聞く。"""
    board = await load_board(session, household_id)
    for receipt in board.waiting():
        rows = board.candidates(receipt)[:MAX_CHOICES]
        if rows:
            new = [row.source_id for row in rows if row.source_id not in receipt.match_asked]
            receipt.match_asked = [*receipt.match_asked, *new]
            await session.commit()
            return _question(receipt, rows)
    return None


def _question(receipt: Receipt, rows: list[Transaction]) -> Reply:
    """前に送ったボタンを押しても同じ明細を指すように、番号は match_asked の位置で決める。"""
    numbered = sorted(((receipt.match_asked.index(row.source_id) + 1, row) for row in rows), key=lambda x: x[0])
    lines = [
        f"【{receipt.id} 番】{describe(receipt)} のレシートは、どの明細ですか?",
        *(f"{n}. {row_text(row)}" for n, row in numbered),
    ]
    buttons = [f"{STATEMENT} {receipt.id}-{n}" for n, _ in numbered]
    return Reply("\n".join(lines), (*buttons, f"{NOT_THERE} {receipt.id}-{len(receipt.match_asked)}"))


async def after_import(session: AsyncSession, household_id: str) -> Reply | None:
    """取り込みは済んでいるので、ここで失敗しても取り込みの結果は返せるようにする。"""
    if not config.settings.receipt_enabled:
        return None
    try:
        report = _report(await rematch(session, household_id))
        question = await next_question(session, household_id)
    except Exception as e:  # DB の例外の文には明細の値が入りうるので、種類だけを残す
        logger.error("receipt matching failed: %s", type(e).__name__)
        await session.rollback()
        return None
    return _join(report, question) if report or question else None


async def _after_answer(session: AsyncSession, household_id: str, text: str) -> Reply:
    """答えで覚えた店名により、ほかのレシートも決まることがある。"""
    report = _report(await rematch(session, household_id))
    return _join(Reply(text), report, await next_question(session, household_id))


def _find(board: Board, receipt_id: int | None) -> Receipt | None:
    return next((r for r in board.receipts if r.id == receipt_id), None)


def _chosen(board: Board, receipt: Receipt, number: int) -> Transaction | None:
    """聞いたときの番号の明細。そのあとで使われた・変わったものは選べない。"""
    if receipt not in board.waiting() or not 0 < number <= len(receipt.match_asked):
        return None
    wanted = receipt.match_asked[number - 1]
    return next((row for row in board.candidates(receipt) if row.source_id == wanted), None)


async def choose(session: AsyncSession, household_id: str, receipt_id: int, number: int) -> Reply:
    async with lock:
        board = await load_board(session, household_id)
        receipt = _find(board, receipt_id)
        row = _chosen(board, receipt, number) if receipt else None
        if row is not None:
            link(receipt, row, USER)
            await session.commit()
    if receipt is None:
        return Reply(NO_RECEIPT)
    if row is None:
        text = OUTDATED
        if receipt.transaction_source_id is not None:
            text = f"{describe(receipt)} は、もうつながっています。違うときは「{UNLINK} {receipt.id}」と送ってください。"
        return _join(Reply(text), await next_question(session, household_id))
    return await _after_answer(session, household_id, f"{describe(receipt)} を明細とつなぎました。\n{row_text(row)}")


async def not_there(session: AsyncSession, household_id: str, receipt_id: int, number: int) -> Reply:
    """number は、聞いたときの最後の番号。そのあとで見つかった明細は、まだ見せていないので残す。"""
    receipt = _find(await load_board(session, household_id), receipt_id)
    if receipt is None:
        return Reply(NO_RECEIPT)
    receipt.match_rejected = sorted({*receipt.match_rejected, *receipt.match_asked[:number]})
    await session.commit()
    text = f"わかりました。{describe(receipt)} は、次に CSV を取り込んだときにまた調べます。"
    return await _after_answer(session, household_id, text)


async def take_off(session: AsyncSession, household_id: str, receipt_id: int) -> Reply:
    receipt = _find(await load_board(session, household_id), receipt_id)
    if receipt is None or receipt.transaction_source_id is None:
        return Reply("そのレシートは、明細とつながっていません。")
    receipt.match_rejected = sorted({*receipt.match_rejected, receipt.transaction_source_id})
    unlink(receipt)
    await session.commit()
    return await _after_answer(session, household_id, f"{describe(receipt)} を明細から外しました。")


async def overview(session: AsyncSession, household_id: str) -> Reply:
    """「レシート 明細」への返事。"""
    report = _report(await rematch(session, household_id))
    board = await load_board(session, household_id)
    today = date.today()
    waiting = board.waiting()
    missing = [r for r in waiting if is_missing(r, today)]
    linked = sum(r.transaction_source_id is not None for r in board.receipts)
    lines = [f"明細とつながっているレシート: {linked}枚"]
    for title, receipts in (
        ("まだ明細が見つからない", [r for r in waiting if r not in missing]),
        ("明細なし (現金など)", missing),
    ):
        if receipts:
            lines += [f"{title}: {len(receipts)}枚", *_listed([f"・{r.id} 番 {describe(r)}" for r in receipts])]
    return _join(report, Reply("\n".join(lines)), await next_question(session, household_id))
