"""前に人が直した店名・品名・分類を、次の読み取りに使う。LLM には渡さず、読んだ文字が同じときだけ置き換える。"""

from __future__ import annotations

from dataclasses import dataclass, replace

from repositories.receipt import fixed_receipts
from services.receipts.content import load, restore
from services.receipts.parse import NO_NAME, ReadItem, ReadReceipt
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class Learned:
    read: ReadReceipt
    positions: tuple[int, ...] = ()  # 置き換えた品の番号
    is_store_changed: bool = False


def _label(item: ReadItem) -> tuple[str, str, str, str]:
    return item.name, item.category, item.subcategory, item.detail


async def apply_learned(
    session: AsyncSession, household_id: str, read: ReadReceipt, *, before_id: int | None = None
) -> Learned:
    """新しい直しを優先する。金額は買うたびに変わるので使わない。"""
    pairs = [
        (restore(receipt.original), await load(session, receipt))
        for receipt in await fixed_receipts(session, household_id, before_id=before_id)
    ]
    store = next(
        (now.store for old, now in pairs if read.store and now.read_store == read.store and old.store != now.store),
        read.store,
    )
    known: dict[str, ReadItem] = {}
    for old, now in pairs:
        if now.store != store:
            continue
        before = {i.position: _label(i) for i in old.items}
        for item in now.items:
            if item.read_name and item.read_name != NO_NAME and before.get(item.position) != _label(item):
                known.setdefault(item.read_name, item)

    items, positions = [], []
    for item in read.items:
        fixed = known.get(item.read_name)
        if fixed is None or _label(fixed) == _label(item):
            items.append(item)
            continue
        name, category, subcategory, detail = _label(fixed)
        items.append(replace(item, name=name, category=category, subcategory=subcategory, detail=detail))
        positions.append(item.position)
    return Learned(replace(read, store=store, items=tuple(items)), tuple(positions), store != read.store)
