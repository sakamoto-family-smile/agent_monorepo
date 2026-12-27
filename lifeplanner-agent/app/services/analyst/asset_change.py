"""資産が増えた・減った要因を分ける。

確かに言えるのは「資産の増減 = 収支 + 年金・ポイントの増減 + 残り」まで。残りには投資の値動きのほか、
カードの引き落としの時期のずれなども入るので、値動きの額とは言い切らない。
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from models.db import HouseholdQuestion, Transaction
from repositories.asset_history import History, load_history
from repositories.household_question import list_questions
from repositories.transaction import counted_conditions
from services.analyst.coverage import ImportedDays, Span
from services.analyst.questions import (
    MEANINGS,
    NOT_BALANCE,
    UNCATEGORIZED,
    Movement,
    Question,
    describe,
    find_unclear,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

_SEPARATE_TYPES = ("年金", "ポイント")  # 家計の収支にも投資にも入らないもの
_SECURITIES = ("証券", "シヨウケン", "ショウケン")
_MAX_LARGE = 5
_MAX_CATEGORIES = 6
_MAX_MONTHS = 13
_REST_NOTE = "投資の値動きのほか、カードの引き落としの時期のずれや、明細に出ない動きを含む。値動きだけの額ではない"


@dataclass(frozen=True)
class AssetChange:
    span: Span  # 明細を見た期間
    data: dict[str, Any]
    history: History  # 比べた 2 日と、その間の残高
    counted: tuple[Movement, ...]  # この期間の収支に数えた明細
    unclear: tuple[Question, ...]  # 金額の大きい順

    @property
    def question(self) -> Question | None:
        return self.unclear[0] if self.unclear else None


def _balance_days(history: History, start: date, end: date) -> tuple[date, date] | None:
    """比べる 2 日。はじめは期間の前日まででいちばん新しい日 (無ければ期間の中の最初の日)。"""
    earlier = [d for d in history if d < start]
    within = [d for d in history if start <= d <= end]
    if not within:
        return None
    first = max(earlier) if earlier else min(within)
    return (first, max(within)) if first < max(within) else None


async def load_movements(session: AsyncSession, household_id: str) -> list[Movement]:
    rows = await session.execute(
        select(
            Transaction.source_id,
            Transaction.date,
            Transaction.content,
            Transaction.amount,
            Transaction.category,
            Transaction.subcategory,
        )
        .where(*counted_conditions(household_id))
        .order_by(Transaction.date, Transaction.id)
    )
    return [
        Movement(
            source_id=r.source_id,
            day=r.date,
            store=r.content or "(店名なし)",
            yen=int(r.amount),
            category=r.category or UNCATEGORIZED,
            subcategory=r.subcategory or UNCATEGORIZED,
        )
        for r in rows
    ]


def not_balance_sources(known: list[HouseholdQuestion]) -> set[str]:
    """家族の答えで、収支に入れないとわかった明細 (資産を売ったお金など) の source_id。"""
    return {q.deposit_source_id for q in known if q.meaning in NOT_BALANCE}


async def _moved_to_securities(session: AsyncSession, household_id: str, span: Span) -> int:
    """証券会社へ振り替えたお金の合計。口座名は読まず、明細の内容だけで見分ける。"""
    rows = await session.execute(
        select(Transaction.content, Transaction.amount).where(
            Transaction.household_id == household_id,
            Transaction.is_transfer.is_(True),
            Transaction.removed_at.is_(None),
            Transaction.amount < 0,
            Transaction.date >= span.start,
            Transaction.date <= span.end,
        )
    )
    return -sum(
        int(amount)
        for content, amount in rows
        if any(word in unicodedata.normalize("NFKC", content) for word in _SECURITIES)
    )


def _signed_change(before: int, after: int) -> dict[str, Any]:
    change = after - before
    return {
        "start_yen": before,
        "end_yen": after,
        "change_yen": change,
        "direction": "増えた" if change > 0 else "減った" if change < 0 else "同じ",
    }


def _by_type(first: dict[str, int], last: dict[str, int]) -> list[dict[str, Any]]:
    names = list(dict.fromkeys([*first, *last]))
    rows = [{"name": n, **_signed_change(first.get(n, 0), last.get(n, 0))} for n in names]
    return sorted(rows, key=lambda r: abs(r["change_yen"]), reverse=True)


def _month_ends(history: History, first: date, last: date) -> list[dict[str, Any]]:
    ends = {d.strftime("%Y-%m"): d for d in history if first <= d <= last}
    return [
        {"name": d.isoformat(), "amount_yen": sum(history[d].values())}
        for d in list(ends.values())[-_MAX_MONTHS:]
    ]


def _row(m: Movement) -> dict[str, Any]:
    return {"date": m.day.isoformat(), "store": m.store, "category": m.category, "amount_yen": abs(m.yen)}


def _factors(change: int, by_type: list[dict[str, Any]], counted: list[Movement]) -> dict[str, Any]:
    income = sum(m.yen for m in counted if m.yen > 0)
    expense = -sum(m.yen for m in counted if m.yen < 0)
    separate = [
        {"name": f"{r['name']}の増減", "change_yen": r["change_yen"], "direction": r["direction"]}
        for r in by_type
        if r["name"].startswith(_SEPARATE_TYPES)
    ]
    rest = change - (income - expense) - sum(r["change_yen"] for r in separate)
    spent: Counter[str] = Counter()
    for m in counted:
        if m.yen < 0:
            spent[m.category] -= m.yen
    large = sorted((m for m in counted if m.yen < 0), key=lambda m: m.yen)[:_MAX_LARGE]
    return {
        "income_yen": income,
        "expense_yen": expense,
        "balance_yen": income - expense,
        "balance_result": "黒字" if income >= expense else "赤字",
        "other_factors": separate,
        "rest_yen": rest,
        "rest_direction": "増やす方向" if rest > 0 else "減らす方向",
        "rest_note": _REST_NOTE,
        "expense_by_category": [
            {"name": name, "amount_yen": yen} for name, yen in spent.most_common(_MAX_CATEGORIES)
        ],
        "large_expenses": [_row(m) for m in large],
    }


def _known_facts(known: list[HouseholdQuestion], span: Span) -> list[dict[str, Any]]:
    return [
        {
            "what": describe(q.kind, q.day, q.asset_type),
            "amount_yen": int(q.amount),
            "answer": MEANINGS.get(q.meaning or "", ""),
            "family_said": q.note,
        }
        for q in known
        if q.meaning and span.start <= q.day <= span.end
    ]


async def analyze(
    session: AsyncSession, household_id: str, imported: ImportedDays, start: date, end: date
) -> AssetChange | None:
    """残高が 2 日分そろわなければ None。"""
    history = await load_history(session, household_id)
    # 残高のほうが新しいときは、明細のある日までで比べる (そうしないと収支を出せない)
    known_until = min(end, imported.last_day or end)
    days = _balance_days(history, start, known_until) or _balance_days(history, start, end)
    if days is None:
        return None
    first, last = days
    span = Span(first + timedelta(days=1), last)
    movements = await load_movements(session, household_id)
    known = await list_questions(session, household_id)
    by_type = _by_type(history[first], history[last])
    total = _signed_change(sum(history[first].values()), sum(history[last].values()))
    data: dict[str, Any] = {
        "start_balance_date": first.isoformat(),
        "end_balance_date": last.isoformat(),
        **total,
        "by_asset_type": by_type,
        "month_end_totals": _month_ends(history, first, last),
        "moved_to_securities_yen": await _moved_to_securities(session, household_id, span),
        "loans_note": "ローンなどの負債は入っていない",
    }
    not_balance = not_balance_sources(known)
    within = [m for m in movements if span.start <= m.day <= span.end]
    counted = [m for m in within if m.source_id not in not_balance]
    if imported.coverage(span).status == "complete":
        excluded = [_row(m) for m in within if m.source_id in not_balance]
        data |= _factors(total["change_yen"], by_type, counted)
        if excluded:
            data["excluded_from_balance"] = excluded
    else:
        data["note"] = "明細の一部が取り込まれていないので、収支と残りは出せない。種類ごとの増減だけを答える"
    unclear = find_unclear(history, movements, known, span)
    data["known_facts"] = _known_facts(known, span)
    data["unclear"] = [{"what": q.what, "amount_yen": q.amount} for q in unclear[:_MAX_LARGE]]
    return AssetChange(
        span=span,
        data=data,
        history={d: amounts for d, amounts in history.items() if first <= d <= last},
        counted=tuple(counted),
        unclear=tuple(unclear),
    )
