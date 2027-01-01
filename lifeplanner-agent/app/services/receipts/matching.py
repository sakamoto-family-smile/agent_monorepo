"""レシートを、マネーフォワードの明細にひもづける (PROPOSAL-0022 §4.4.7)。LLM は使わない。

金額・日付・店名が合う明細が 1 つに決まれば自動でつなぎ、決まらないものは人に聞く (services/receipts/statement.py)。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from models.db import Receipt, Transaction
from repositories.receipt import receipts_to_match, transactions_for_receipts
from services.receipts.store_names import is_same_store, normalize
from sqlalchemy.ext.asyncio import AsyncSession

AUTO, USER = "auto", "user"
# カードの明細は、買った日より後の日付で載ることがある
DAYS_BEFORE, DAYS_AFTER = timedelta(days=1), timedelta(days=5)
# これだけ待っても明細が無ければ、現金などで払ったとみる
MISSING_AFTER = timedelta(days=45)

# 明細に載らない払い方
_NOT_IN_STATEMENT = re.compile(r"ポイント|point|クーポン|coupon|商品券|ギフト|値引|割引", re.IGNORECASE)
# 2 つの処理が同じ明細を取り合わないように
lock = asyncio.Lock()
MAX_CONTENT = 30


@dataclass(frozen=True)
class Link:
    receipt: Receipt
    transaction: Transaction


@dataclass(frozen=True)
class Result:
    linked: tuple[Link, ...] = ()  # 新しく自動でつないだもの
    dropped: int = 0  # 明細が消えた・変わったため外れて、代わりも見つからないもの


def row_text(row: Transaction) -> str:
    return f"{row.date:%-m/%-d} {row.content[:MAX_CONTENT]} {-int(row.amount):,}円 ({row.account})"


def is_usable(receipt: Receipt) -> bool:
    return receipt.status == "ok" and receipt.duplicate_of is None


def is_missing(receipt: Receipt, today: date) -> bool:
    return receipt.purchased_on is not None and today - receipt.purchased_on > MISSING_AFTER


def amounts(receipt: Receipt) -> set[int]:
    """明細に載るはずの金額。ポイントなどで払った分は除く。"""
    if not receipt.payments:
        return {int(receipt.total)} if receipt.total else set()
    return {
        p["amount"] for p in receipt.payments if p["amount"] > 0 and not _NOT_IN_STATEMENT.search(p["method"])
    }


def _fits(receipt: Receipt, row: Transaction, *, any_day: bool = False) -> bool:
    if receipt.purchased_on is None or -int(row.amount) not in amounts(receipt):
        return False
    return any_day or receipt.purchased_on - DAYS_BEFORE <= row.date <= receipt.purchased_on + DAYS_AFTER


class Board:
    """ある時点の、レシートと、その候補になりうる明細。"""

    def __init__(self, receipts: Iterable[Receipt], rows: Iterable[Transaction]) -> None:
        self.receipts = list(receipts)
        self.rows = {row.source_id: row for row in rows}
        # 人がつないだ店名の組は、次から同じ店とみなす
        self._pairs = {
            (normalize(r.store), normalize(self.rows[r.transaction_source_id].content))
            for r in self.receipts
            if r.matched_by == USER and r.transaction_source_id in self.rows
        }

    @staticmethod
    def is_counted(row: Transaction) -> bool:
        return row.removed_at is None and row.is_target and not row.is_transfer

    def is_still_right(self, receipt: Receipt) -> bool:
        row = self.rows.get(receipt.transaction_source_id)
        return (
            row is not None
            and is_usable(receipt)
            and self.is_counted(row)
            and _fits(receipt, row, any_day=receipt.matched_by == USER)
        )

    def candidates(self, receipt: Receipt) -> list[Transaction]:
        """金額と日付が合い、ほかのレシートとつながっていない明細。日付順。"""
        taken = {r.transaction_source_id for r in self.receipts if r.transaction_source_id}
        found = [
            row
            for row in self.rows.values()
            if row.source_id not in taken
            and row.source_id not in receipt.match_rejected
            and self.is_counted(row)
            and _fits(receipt, row)
        ]
        return sorted(found, key=lambda row: (row.date, row.id))

    def waiting(self) -> list[Receipt]:
        return [r for r in self.receipts if is_usable(r) and r.transaction_source_id is None]

    def _is_same_store(self, receipt: Receipt, row: Transaction) -> bool:
        pair = normalize(receipt.store), normalize(row.content)
        return pair in self._pairs or is_same_store(*pair)

    def pick(self, receipt: Receipt, *, same_day: bool) -> Transaction | None:
        """店名も合う明細が 1 つに決まるとき。日・店・口座が同じものが並ぶなら、どれでも同じなので最初の 1 つ。"""
        found = [row for row in self.candidates(receipt) if self._is_same_store(receipt, row)]
        if same_day:
            found = [row for row in found if row.date == receipt.purchased_on]
        kinds = {(row.date, normalize(row.content), row.account) for row in found}
        return found[0] if len(kinds) == 1 else None


async def load_board(session: AsyncSession, household_id: str) -> Board:
    receipts = await receipts_to_match(session, household_id)
    days = [r.purchased_on for r in receipts if r.purchased_on]
    rows = await transactions_for_receipts(
        session,
        household_id,
        source_ids=[r.transaction_source_id for r in receipts if r.transaction_source_id],
        amounts={a for r in receipts for a in amounts(r)},
        start=min(days) - DAYS_BEFORE if days else None,
    )
    return Board(receipts, rows)


def unlink(receipt: Receipt) -> None:
    receipt.transaction_source_id = None
    receipt.matched_by = None


def link(receipt: Receipt, row: Transaction, by: str) -> None:
    receipt.transaction_source_id = row.source_id
    receipt.matched_by = by


async def rematch(session: AsyncSession, household_id: str) -> Result:
    """正しくなくなったものを外し、決められるものをつないで commit する。"""
    async with lock:
        board = await load_board(session, household_id)
        dropped = [r for r in board.receipts if r.transaction_source_id and not board.is_still_right(r)]
        for receipt in dropped:
            unlink(receipt)
        # 1 つの明細を 2 枚が入れ替わりに使えるように、外したことを先に書く
        await session.flush()
        linked = []
        # 同じ店で続けて同じ額を買ったとき取り違えないように、日付まで同じものを先に決める
        for same_day in (True, False):
            for receipt in board.waiting():
                row = board.pick(receipt, same_day=same_day)
                if row is not None:
                    link(receipt, row, AUTO)
                    linked.append(Link(receipt, row))
        await session.commit()
    lost = [r for r in dropped if is_usable(r) and r.transaction_source_id is None]
    return Result(tuple(linked), len(lost))


async def match_note(session: AsyncSession, receipt: Receipt) -> str:
    """レシートの中身が変わったあとに調べ直し、つながっていれば 1 行で返す。"""
    await rematch(session, receipt.household_id)
    row = (await load_board(session, receipt.household_id)).rows.get(receipt.transaction_source_id)
    return f"明細: {row_text(row)}" if row else ""
