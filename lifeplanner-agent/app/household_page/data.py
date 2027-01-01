"""画面に渡す数字を作る。LINE の答えと同じ集計 (services/analyst/asset_change.py) を使う。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any
from urllib.parse import quote

import config
from household_page.recurring import Recurring
from models.db import Receipt
from repositories.asset_history import History
from repositories.household_question import list_questions
from repositories.receipt import doubtful_receipts
from services import database
from services.analyst.asset_change import AssetChange, analyze, load_movements, not_balance_sources
from services.analyst.coverage import JST, ImportedDays, Span, load_imported_days
from services.analyst.questions import DROP, Movement, Question
from services.receipts.breakdown import Line, Splits, load_lines, split_by_category
from services.receipts.matching import is_missing, load_board
from sqlalchemy.ext.asyncio import AsyncSession

PERIODS = (3, 6, 12)  # か月
_MAX_POINTS = 60  # 折れ線の点の数の目安
_MAX_LARGE = 8
_MAX_UNCLEAR = 3
_MAX_LABELS = 15
_MAX_RECEIPTS = 20


async def load() -> dict[str, Any]:
    today = datetime.now(JST).date()
    async with database.session_scope() as session:
        return await build(session, config.settings.line_household_id, today)


async def build(session: AsyncSession, household_id: str, today: date) -> dict[str, Any]:
    imported = await load_imported_days(session, household_id)
    if imported.last_day is None:
        return {"periods": {}}
    end = min(today, imported.last_day)
    not_balance = not_balance_sources(await list_questions(session, household_id))
    movements = [m for m in await load_movements(session, household_id) if m.source_id not in not_balance]
    recurring = Recurring(movements)
    lines = await load_lines(session, household_id)
    periods = {}
    for months in PERIODS:
        span = Span(_first_day(end, months), end)
        change = await analyze(session, household_id, imported, span.start, span.end)
        periods[str(months)] = _view(change, span, imported, movements, recurring, lines)
    return {"periods": periods, "receipts": await _receipts(session, household_id, today)}


def _first_day(end: date, months: int) -> date:
    """end の月を含めて months か月分の、最初の日。"""
    index = end.year * 12 + end.month - months
    return date(index // 12, index % 12 + 1, 1)


def _view(
    change: AssetChange | None,
    asked: Span,
    imported: ImportedDays,
    movements: list[Movement],
    recurring: Recurring,
    lines: list[Line],
) -> dict[str, Any]:
    span = change.span if change else asked
    counted = change.counted if change else [m for m in movements if span.start <= m.day <= span.end]
    spent = [m for m in counted if m.yen < 0]
    return {
        "from": span.start.isoformat(),
        "to": span.end.isoformat(),
        "complete": imported.coverage(span).status == "complete",
        "assets": _assets(change) if change else None,
        "months": _months(span, counted),
        "categories": _categories(spent, split_by_category(lines)),
        "items": _items(spent, [x for x in lines if span.start <= x.day <= span.end]),
        "large": _large(spent, recurring),
    }


def _assets(change: AssetChange) -> dict[str, Any]:
    data = change.data
    days = _shown_days(change.history, change.unclear)
    return {
        "end": data["end_yen"],
        "change": data["change_yen"],
        "trend": [[d.isoformat(), sum(change.history[d].values())] for d in days],
        "types": [
            {
                "name": t["name"],
                "end": t["end_yen"],
                "change": t["change_yen"],
                "points": [change.history[d].get(t["name"], 0) for d in days],
            }
            for t in sorted(data["by_asset_type"], key=lambda t: t["end_yen"], reverse=True)
            if t["end_yen"] or t["change_yen"]
        ],
        "factors": _factors(data),
        "unclear": [
            {"date": q.day.isoformat(), "drop": q.kind == DROP, "what": q.asset_type, "yen": q.amount, "text": q.text}
            for q in change.unclear[:_MAX_UNCLEAR]
        ],
        "unclear_more": max(0, len(change.unclear) - _MAX_UNCLEAR),
        "line_url": _line_url(change.span) if change.unclear else "",
    }


def _shown_days(history: History, unclear: tuple[Question, ...]) -> list[date]:
    """日ごとの細かい揺れを間引く。両端と、わからない動きの前後は残す。"""
    days = list(history)
    step = max(1, len(days) // _MAX_POINTS)
    shown = {*days[::step], days[-1]}
    drops = {q.day for q in unclear if q.kind == DROP}
    for before, day in zip(days, days[1:], strict=False):
        if day in drops:
            shown |= {before, day}
    return sorted(shown)


def _factors(data: dict[str, Any]) -> list[dict[str, Any]]:
    """足すと資産の増減になる 3 つ。明細がそろっていない期間は出せないので空。"""
    if "balance_yen" not in data:
        return []
    return [
        {
            "name": "収支",
            "note": f"収入 {data['income_yen']:,}円 − 支出 {data['expense_yen']:,}円",
            "yen": data["balance_yen"],
        },
        {
            "name": "年金・ポイント",
            "note": "積み立てと値動き",
            "yen": sum(f["change_yen"] for f in data["other_factors"]),
        },
        {"name": "そのほか", "note": "投資の値動き、わからない動きなど", "yen": data["rest_yen"]},
    ]


def _line_url(span: Span) -> str:
    """要因を聞く文を入れた状態で LINE のトークを開く。送ると、わからない動きを聞き返してくる。"""
    basic_id = config.settings.line_bot_basic_id
    if not basic_id:
        return ""
    text = f"{span.start} から {span.end} の資産の増減の要因は?"
    return f"https://line.me/R/oaMessage/{quote(basic_id, safe='')}/?{quote(text, safe='')}"


def _months(span: Span, counted: list[Movement] | tuple[Movement, ...]) -> list[dict[str, Any]]:
    income: Counter[str] = Counter()
    expense: Counter[str] = Counter()
    for m in counted:
        month = m.day.strftime("%Y-%m")
        if m.yen > 0:
            income[month] += m.yen
        else:
            expense[month] -= m.yen
    first, last = (d.year * 12 + d.month - 1 for d in (span.start, span.end))
    names = [f"{i // 12}-{i % 12 + 1:02}" for i in range(first, last + 1)]
    return [{"month": n, "income": income[n], "expense": expense[n]} for n in names]


def _categories(spent: list[Movement], splits: Splits) -> list[dict[str, Any]]:
    """レシートとつながった明細は、品目の分類に分けて足す。"""
    totals: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for m in spent:
        for (category, subcategory), yen in (splits.get(m.source_id) or {(m.category, m.subcategory): -m.yen}).items():
            totals[category][subcategory] += yen
    rows = [{"name": name, "yen": subs.total(), "subs": subs.most_common()} for name, subs in totals.items()]
    return sorted(rows, key=lambda r: r["yen"], reverse=True)


def _items(spent: list[Movement], lines: list[Line]) -> dict[str, Any] | None:
    """レシートの品目の、いちばん細かい分類ごとの額。1 つも無ければ空。"""
    if not lines:
        return None
    totals: Counter[str] = Counter()
    for line in lines:
        totals[line.label] += line.yen
    linked = {line.source_id for line in lines}
    whole = -sum(m.yen for m in spent)
    covered = -sum(m.yen for m in spent if m.source_id in linked)
    return {
        "labels": totals.most_common(_MAX_LABELS),
        "total": totals.total(),
        "percent": round(covered / whole * 100, 1) if whole else 0,
        "linked": len(linked - {None}),
        "loose": sum(line.yen for line in lines if line.source_id is None),
    }


async def _receipts(session: AsyncSession, household_id: str, today: date) -> dict[str, Any]:
    """人の手が要るレシート。写真は出さない。"""
    waiting = (await load_board(session, household_id)).waiting()
    missing = [r for r in waiting if is_missing(r, today)]
    return {
        "check": [_receipt(r) for r in (await doubtful_receipts(session, household_id))[:_MAX_RECEIPTS]],
        "missing": [_receipt(r) for r in missing[-_MAX_RECEIPTS:][::-1]],
        "waiting": len(waiting) - len(missing),
    }


def _receipt(receipt: Receipt) -> dict[str, Any]:
    return {
        "id": receipt.id,
        "date": receipt.purchased_on.isoformat() if receipt.purchased_on else "",
        "store": receipt.store or "(店名不明)",
        "yen": None if receipt.total is None else int(receipt.total),
    }


def _large(spent: list[Movement], recurring: Recurring) -> list[dict[str, Any]]:
    once = sorted((m for m in spent if m not in recurring), key=lambda m: m.yen)
    return [
        {"date": m.day.isoformat(), "store": m.store, "category": m.subcategory, "yen": -m.yen}
        for m in once[:_MAX_LARGE]
    ]
