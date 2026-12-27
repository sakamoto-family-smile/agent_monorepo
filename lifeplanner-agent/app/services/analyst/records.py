"""集計に使う明細の読み出し。口座名・メモ・ME の ID は、ここで読まないことで LLM に渡らないようにする。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from models.db import Transaction
from repositories.transaction import counted_conditions
from services.analyst.coverage import Span
from services.analyst.params import Filters
from services.analyst.questions import UNCATEGORIZED
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

WEEKDAYS = ("月曜日", "火曜日", "水曜日", "木曜日", "金曜日", "土曜日", "日曜日")


@dataclass(frozen=True)
class Record:
    day: date
    store: str
    yen: int  # 支出は負
    category: str
    subcategory: str

    @property
    def month(self) -> str:
        return self.day.strftime("%Y-%m")

    @property
    def weekday(self) -> str:
        return WEEKDAYS[self.day.weekday()]


GROUP_KEYS: dict[str, Callable[[Record], str]] = {
    "month": lambda r: r.month,
    "category": lambda r: r.category,
    "subcategory": lambda r: f"{r.category}/{r.subcategory}",
    "store": lambda r: r.store,
    "weekday": lambda r: r.weekday,
}


async def fetch_records(
    session: AsyncSession, household_id: str, span: Span, filters: Filters, kind: str
) -> list[Record]:
    """条件に合う明細を古い順で返す。振替・計算対象外・消えた行は除く。"""
    conditions = [
        *counted_conditions(household_id),
        Transaction.date >= span.start,
        Transaction.date <= span.end,
    ]
    if kind != "any":
        conditions.append(Transaction.amount < 0 if kind == "expense" else Transaction.amount > 0)
    if filters.expense_type != "any":
        conditions.append(Transaction.expense_type == filters.expense_type)
    if filters.store_keywords:
        conditions.append(
            or_(*(Transaction.content.icontains(k, autoescape=True) for k in filters.store_keywords))
        )
    rows = await session.execute(
        select(
            Transaction.date,
            Transaction.content,
            Transaction.amount,
            Transaction.category,
            Transaction.subcategory,
        )
        .where(*conditions)
        .order_by(Transaction.date, Transaction.id)
    )
    records = (
        Record(
            day=r.date,
            store=r.content or "(店名なし)",
            yen=int(r.amount),
            category=r.category or UNCATEGORIZED,
            subcategory=r.subcategory or UNCATEGORIZED,
        )
        for r in rows
    )
    return [
        r
        for r in records
        if (not filters.categories or r.category in filters.categories)
        and (not filters.subcategories or r.subcategory in filters.subcategories)
    ]


async def category_counts(session: AsyncSession, household_id: str) -> dict[str, dict[str, int]]:
    """大項目 → 中項目 → 件数。"""
    rows = await session.execute(
        select(Transaction.category, Transaction.subcategory).where(*counted_conditions(household_id))
    )
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for category, subcategory in rows:
        counts[category or UNCATEGORIZED][subcategory or UNCATEGORIZED] += 1
    return {c: dict(subs) for c, subs in sorted(counts.items())}


def group(records: Iterable[Record], group_by: str) -> dict[str, list[Record]]:
    key = GROUP_KEYS[group_by]
    grouped: dict[str, list[Record]] = defaultdict(list)
    for record in records:
        grouped[key(record)].append(record)
    return dict(grouped)


def total(records: Iterable[Record]) -> int:
    """金額の合計 (支出も正の数で返す)。収入と支出が混ざったものには使わない。"""
    return abs(sum(r.yen for r in records))
