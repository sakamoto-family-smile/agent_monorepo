"""レシートの品目を探して、まとめる。レシートがある買い物しかわからないので、その割合を必ず添える。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from services.analyst.params import Filters, ItemParams
from services.analyst.records import Record, total
from services.receipts.breakdown import Line
from services.receipts.categories import DETAIL_HOMES
from services.receipts.store_names import normalize

_MAX_ITEMS = 10
NO_ITEMS_NOTE = (
    "条件に合う品目は、写真のあるレシートの中には無い。レシートの無い買い物はわからないので、"
    "0 円とは言わず「レシートでは見つからない」と答える"
)

_GROUP_KEYS: dict[str, Callable[[Line], str]] = {
    "detail": lambda x: x.label,
    "item": lambda x: x.name,
    "category": lambda x: x.category,
    "store": lambda x: x.store,
    "month": lambda x: x.day.strftime("%Y-%m"),
}


def _has(words: list[str], text: str) -> bool:
    name = normalize(text)
    return not words or any((key := normalize(w)) and key in name for w in words)


def find(lines: list[Line], params: ItemParams) -> list[Line]:
    return [
        x
        for x in lines
        if params.start_date <= x.day <= params.end_date
        and _has(params.item_keywords, x.name)
        and _has(params.store_keywords, x.store)
        and (not params.details or x.detail in params.details)
        and (not params.categories or x.category in params.categories)
    ]


def scope(found: list[Line], params: ItemParams) -> Filters:
    """レシートがある割合を、どの大項目の支出に対して出すか。"""
    names = params.categories or [DETAIL_HOMES[d][0] for d in params.details if d in DETAIL_HOMES]
    return Filters(categories=list(dict.fromkeys(names or [x.category for x in found]))[:20])


def share(records: list[Record]) -> float | None:
    """支出のうち、レシートとつながっている分の割合。"""
    whole = total(records)
    return round(total(r for r in records if r.has_receipt) / whole * 100, 1) if whole else None


def _group(name: str, lines: list[Line]) -> dict[str, Any]:
    return {
        "name": name,
        "amount_yen": sum(x.yen for x in lines),
        "item_count": len(lines),
        "quantity_count": sum(x.quantity for x in lines),
    }


def summarize(found: list[Line], params: ItemParams) -> dict[str, Any]:
    grouped: dict[str, list[Line]] = {}
    for line in found:
        grouped.setdefault(_GROUP_KEYS[params.group_by](line), []).append(line)
    rows = [_group(name, lines) for name, lines in grouped.items()]
    if params.group_by == "month":
        rows = sorted(rows, key=lambda r: r["name"])[-params.top_n :]
    else:
        rows = sorted(rows, key=lambda r: r["amount_yen"], reverse=True)[: params.top_n]
    data: dict[str, Any] = {
        "total_yen": sum(x.yen for x in found),
        "item_count": len(found),
        "receipt_count": len({x.receipt_id for x in found}),
        "groups": rows,
        "largest_items": [
            {"date": x.day.isoformat(), "store": x.store, "name": x.name, "amount_yen": x.yen}
            for x in sorted(found, key=lambda x: x.yen, reverse=True)[:_MAX_ITEMS]
        ],
    }
    if loose := sum(x.yen for x in found if x.source_id is None):
        data["not_in_statement_yen"] = loose
        data["note"] = "not_in_statement_yen は、明細とまだつながっていない分 (明細の取り込み待ちか、現金など)。合計には入っている"
    return data
