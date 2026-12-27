"""毎月くり返す支払いを見分ける (「大きい買い物」から外すため)。

ME の分類から決まる固定費 (expense_type) には車の購入や税も入っていて、そのまま外すと
見せたい買い物まで消える。そこで、実際に何か月も続いているかで決める。
"""

from __future__ import annotations

from collections import defaultdict

from services.analyst.questions import Movement

_MIN_MONTHS = 3
_TOLERANCE = 0.1  # 同じ支払いとみなす金額の差
_BILLS = frozenset({"住宅", "水道・光熱費", "通信費", "保険"})  # 月ごとに額が変わっても、同じ支払いとみなす分類

_Month = tuple[int, int]


class Recurring:
    def __init__(self, movements: list[Movement]) -> None:
        self._bills: defaultdict[tuple[str, str], set[_Month]] = defaultdict(set)
        self._payments: defaultdict[tuple[str, str], list[tuple[_Month, int]]] = defaultdict(list)
        for m in movements:
            if m.yen >= 0:
                continue
            month = (m.day.year, m.day.month)
            self._bills[(m.category, m.subcategory)].add(month)
            self._payments[(m.store, m.subcategory)].append((month, m.yen))

    def __contains__(self, m: Movement) -> bool:
        if m.category in _BILLS and len(self._bills[(m.category, m.subcategory)]) >= _MIN_MONTHS:
            return True
        same = {
            month
            for month, yen in self._payments[(m.store, m.subcategory)]
            if abs(yen - m.yen) <= abs(m.yen) * _TOLERANCE
        }
        return len(same) >= _MIN_MONTHS
