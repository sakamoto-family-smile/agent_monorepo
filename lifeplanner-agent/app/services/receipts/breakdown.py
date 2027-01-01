"""レシートの品目ごとに、実際に払った額を出す。明細とつながったものは、足すと必ず明細の金額になる。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from fractions import Fraction

from models.db import Receipt, ReceiptItem, Transaction
from repositories.receipt import items_of_many
from services.receipts.categories import FALLBACK
from services.receipts.matching import is_usable, load_board
from sqlalchemy.ext.asyncio import AsyncSession

# 明細の source_id → (大項目, 中項目) → 金額。足すと明細の金額になる
Splits = dict[str, dict[tuple[str, str], int]]


@dataclass(frozen=True)
class Line:
    """品目 1 行。yen は値引き・税・ポイントの分を割り振ったあとの額 (正の数)。"""

    receipt_id: int
    day: date
    store: str
    name: str
    quantity: int
    category: str
    subcategory: str
    detail: str
    yen: int
    source_id: str | None  # つながっている明細。無ければ None

    @property
    def label(self) -> str:
        """いちばん細かい分類。"""
        if self.detail or self.subcategory == FALLBACK:
            return self.detail or self.category
        return self.subcategory


def share_out(items: Sequence[ReceiptItem], *, tax: int, discount: int, paid: int) -> list[int]:
    """paid を品目に割り振る。税は税率の重み、全体の値引きとポイントは金額の重みで分け、端数は大きい品目に寄せる。

    値引きの行など 0 円以下の品目は 0 にして、その分をほかの品目から引く。割り振れなければ空。
    """
    nets = [int(i.amount) - int(i.discount) for i in items]
    plus = [max(n, 0) for n in nets]
    if paid <= 0 or not sum(plus):
        return []
    # 税率のわからない品目が 1 つでもあれば、金額だけで分ける
    rates = [i.tax_rate for i in items]
    taxed = [n * r for n, r in zip(plus, rates, strict=True)] if None not in rates else plus
    if not sum(taxed):
        taxed = plus
    off = Fraction(discount - sum(min(n, 0) for n in nets), sum(plus))
    weights = [max(n * (1 - off) + Fraction(tax * t, sum(taxed)), Fraction(0)) for n, t in zip(plus, taxed, strict=True)]
    whole = sum(weights)
    if not whole:
        return []
    shares = [int(w * paid / whole) for w in weights]
    shares[shares.index(max(shares))] += paid - sum(shares)
    return shares


def _lines(receipt: Receipt, items: list[ReceiptItem], row: Transaction | None) -> list[Line]:
    paid = -int(row.amount) if row else int(receipt.total or 0)
    shares = share_out(items, tax=int(receipt.tax), discount=int(receipt.discount), paid=paid)
    lines = [
        Line(
            receipt_id=receipt.id,
            day=row.date if row else receipt.purchased_on,
            store=receipt.store,
            name=item.name,
            quantity=item.quantity,
            category=item.category,
            subcategory=item.subcategory or FALLBACK,
            detail=item.detail,
            yen=yen,
            source_id=row.source_id if row else None,
        )
        for item, yen in zip(items, shares, strict=False)
        if yen
    ]
    if row is None:
        return lines
    # 品目の分類がわからないときは、ME で付いている分類のまま数える
    return [
        replace(x, category=row.category or FALLBACK, subcategory=row.subcategory or FALLBACK)
        if x.category == FALLBACK
        else x
        for x in lines
    ]


async def load_lines(session: AsyncSession, household_id: str) -> list[Line]:
    """内訳に使えるレシートの品目。明細とつながっていないものは、レシートの日付と合計で数える。"""
    board = await load_board(session, household_id)
    usable = [r for r in board.receipts if is_usable(r) and r.purchased_on]
    items = await items_of_many(session, [r.id for r in usable])
    found = []
    for receipt in usable:
        row = board.rows[receipt.transaction_source_id] if board.is_still_right(receipt) else None
        found += _lines(receipt, items.get(receipt.id, []), row)
    return found


def by_transaction(lines: Sequence[Line]) -> dict[str, list[Line]]:
    """明細の source_id → 品目。"""
    found: dict[str, list[Line]] = {}
    for line in lines:
        if line.source_id is not None:
            found.setdefault(line.source_id, []).append(line)
    return found


def split_by_category(lines: Sequence[Line]) -> Splits:
    splits: Splits = {}
    for source_id, found in by_transaction(lines).items():
        parts: dict[tuple[str, str], int] = {}
        for line in found:
            key = line.category, line.subcategory
            parts[key] = parts.get(key, 0) + line.yen
        splits[source_id] = parts
    return splits


async def load_splits(session: AsyncSession, household_id: str) -> Splits:
    return split_by_category(await load_lines(session, household_id))
