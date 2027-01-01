"""LLM に渡す道具。計算はすべてここで行う。

返す dict のキーは、数の種類で終わりをそろえる (`_yen` / `_percent` / `_count` / `_ratio`)。
grounding.py がこの名前で値を集め、答えの数字と照らす。
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from models.db import HouseholdQuestion
from pydantic import ValidationError
from repositories.asset_history import load_history
from repositories.household_question import save_answer
from services.analyst import asset_change, receipt_items, tables
from services.analyst.coverage import Coverage, ImportedDays, Span
from services.analyst.grounding import extract_claims, find_contacts
from services.analyst.params import (
    AggregateParams,
    AnomalyParams,
    ClarifyParams,
    CompareParams,
    Filters,
    ItemParams,
    NetWorthParams,
    NoParams,
    PeriodParams,
    RecordAnswerParams,
    SearchParams,
    ToolParams,
)
from services.analyst.questions import MEANINGS, Question, describe, possible_meaning
from services.analyst.records import (
    WEEKDAYS,
    Record,
    category_counts,
    count,
    fetch_records,
    group,
    total,
)
from services.anomalies import detect_anomalies
from services.category_mapper import load_category_mapper
from services.import_text import is_confirm_text
from services.networth import compute_networth
from services.receipts.breakdown import load_lines
from sqlalchemy.ext.asyncio import AsyncSession

_KIND_NAMES = {"expense": "支出", "income": "収入", "any": "収入と支出"}
_EXPENSE_TYPE_NAMES = {"fixed": "固定費", "variable": "変動費"}
_NO_MATCH_NOTE = "条件に合う明細は無い。店名や分類の書き方が違う可能性がある"
_NOT_IMPORTED_NOTE = "この期間のデータは取り込まれていない。0 円ではなく、未取り込みと答える"
CLARIFY = "ask_clarification"
RECORD = "record_answer"


class ToolError(ValueError):
    """道具を使えなかった。文は LLM に返す。"""


@dataclass(frozen=True)
class ToolContext:
    session: AsyncSession
    household_id: str
    today: date
    imported: ImportedDays
    asked: HouseholdQuestion | None = None  # この人に最後に聞いたこと
    message: str = ""  # この人の今の発言


@dataclass(frozen=True)
class ToolResult:
    name: str
    data: dict[str, Any]
    condition: str = ""  # 答えの末尾に付ける、実際に使った条件
    table: str = ""  # 文章にできなかったときに代わりに送る表
    question: Question | None = None  # 答えの最後に家族へ聞くこと
    recorded: str = ""  # 覚えたこと。答えの末尾に必ず付ける


# ---------------------------------------------------------------------------
# 共通の部品
# ---------------------------------------------------------------------------


def _percent(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole else None


def _coverage_data(coverage: Coverage) -> dict[str, Any]:
    data: dict[str, Any] = {"status": coverage.status}
    if coverage.missing:
        data["not_imported"] = [str(s) for s in coverage.missing]
    return data


def _describe(span: Span, kind: str = "", filters: Filters | None = None) -> str:
    parts = [str(span), _KIND_NAMES.get(kind, "")]
    if filters is not None:
        parts += [
            "・".join(filters.categories),
            "・".join(filters.subcategories),
            "店名に " + "/".join(filters.store_keywords) if filters.store_keywords else "",
            _EXPENSE_TYPE_NAMES.get(filters.expense_type, ""),
        ]
    return "、".join(p for p in parts if p)


def _receipt_condition(filters: Filters, group_by: str, records: list[Record]) -> str:
    """ME の画面の分類別と数字がずれるので、品目で分けたことを答えの末尾に出す。"""
    if not (filters.categories or filters.subcategories or group_by in ("category", "subcategory")):
        return ""
    found = count(r for r in records if r.has_receipt)
    return f"、うち {found}件はレシートの品目で分類" if found else ""


async def _check_categories(ctx: ToolContext, filters: Filters) -> None:
    """無い分類で調べて「0 円」と答えないよう、名前を確かめる。"""
    if not (filters.categories or filters.subcategories):
        return
    known = await category_counts(ctx.session, ctx.household_id)
    subs = {s for names in known.values() for s in names}
    unknown = [c for c in filters.categories if c not in known]
    unknown += [s for s in filters.subcategories if s not in subs]
    if unknown:
        raise ToolError(
            f"この名前の分類は無い: {'、'.join(unknown)}。大項目は {'、'.join(known)}。"
            "中項目は list_categories で確かめる"
        )


def _month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _months(span: Span) -> list[Span]:
    """期間を月ごとに分ける (端の月は期間の中だけ)。"""
    months = []
    cursor = span.start
    while cursor <= span.end:
        end = min(_month_end(cursor), span.end)
        months.append(Span(cursor, end))
        cursor = end + timedelta(days=1)
    return months


def _is_full_month(span: Span) -> bool:
    return span.start.day == 1 and span.end == _month_end(span.start)


# ---------------------------------------------------------------------------
# aggregate_transactions
# ---------------------------------------------------------------------------


def _monthly_average(ctx: ToolContext, span: Span, records: list[Record]) -> dict[str, Any]:
    """1 か月まるごと取り込んだ月だけで平均を出す (途中の月を混ぜると少なく出るため)。"""
    by_month = group(records, "month")
    full = [
        m for m in _months(span) if _is_full_month(m) and ctx.imported.coverage(m).status == "complete"
    ]
    if len(full) < 2:
        return {}
    totals = [total(by_month.get(m.start.strftime("%Y-%m"), [])) for m in full]
    return {
        "monthly_average_yen": round(sum(totals) / len(totals)),
        "monthly_average_months": [m.start.strftime("%Y-%m") for m in full],
    }


def _month_groups(ctx: ToolContext, span: Span, records: list[Record]) -> list[dict[str, Any]]:
    by_month = group(records, "month")
    rows = []
    for month in _months(span):
        name = month.start.strftime("%Y-%m")
        coverage = ctx.imported.coverage(month)
        if coverage.status == "none":
            rows.append({"name": name, "status": "未取り込み"})
            continue
        row = _group_row(name, by_month.get(name, []), total(records))
        rows.append(row | ({"status": "一部だけ取り込み済み"} if coverage.missing else {}))
    return rows


def _group_row(name: str, records: list[Record], whole: int) -> dict[str, Any]:
    amount = total(records)
    return {
        "name": name,
        "amount_yen": amount,
        "share_percent": _percent(amount, whole),
        "transaction_count": count(records),
    }


def _breakdown(ctx: ToolContext, span: Span, params: AggregateParams, records: list[Record]) -> dict[str, Any]:
    if params.group_by == "month":
        return {"groups": _month_groups(ctx, span, records)}
    grouped = group(records, params.group_by)
    whole = total(records)
    if params.group_by == "weekday":
        return {"groups": [_group_row(d, grouped.get(d, []), whole) for d in WEEKDAYS]}
    rows = sorted(
        (_group_row(name, rs, whole) for name, rs in grouped.items()),
        key=lambda r: r["amount_yen"],
        reverse=True,
    )
    shown, rest = rows[: params.top_n], rows[params.top_n :]
    data: dict[str, Any] = {"groups": shown}
    if rest:
        data["others"] = {
            "group_count": len(rest),
            "amount_yen": sum(r["amount_yen"] for r in rest),
        }
    return data


async def _aggregate(ctx: ToolContext, params: AggregateParams) -> ToolResult:
    await _check_categories(ctx, params)
    span = Span(params.start_date, params.end_date)
    condition = _describe(span, params.kind, params)
    coverage = ctx.imported.coverage(span)
    data: dict[str, Any] = {"condition": condition, "coverage": _coverage_data(coverage)}
    if coverage.status == "none":
        data["note"] = _NOT_IMPORTED_NOTE
        return ToolResult("aggregate_transactions", data, condition, tables.not_imported(condition))
    records = await fetch_records(ctx.session, ctx.household_id, span, params, params.kind)
    condition += _receipt_condition(params, params.group_by, records)
    data |= {"condition": condition, "total_yen": total(records), "transaction_count": count(records)}
    if records:
        data["average_per_transaction_yen"] = round(total(records) / count(records))
        data |= _monthly_average(ctx, span, records)
        data |= _breakdown(ctx, span, params, records)
    else:
        data["note"] = _NO_MATCH_NOTE
    return ToolResult("aggregate_transactions", data, condition, tables.aggregate(data))


# ---------------------------------------------------------------------------
# get_balance
# ---------------------------------------------------------------------------


def _balance_row(records: list[Record]) -> dict[str, Any]:
    income = sum(r.yen for r in records if r.yen > 0)
    expense = -sum(r.yen for r in records if r.yen < 0)
    return {
        "income_yen": income,
        "expense_yen": expense,
        "balance_yen": income - expense,
        "result": "黒字" if income >= expense else "赤字",
        "saving_rate_percent": _percent(income - expense, income),
    }


async def _balance(ctx: ToolContext, params: PeriodParams) -> ToolResult:
    span = Span(params.start_date, params.end_date)
    condition = _describe(span, "any")
    coverage = ctx.imported.coverage(span)
    data: dict[str, Any] = {"condition": condition, "coverage": _coverage_data(coverage)}
    if coverage.status == "none":
        data["note"] = _NOT_IMPORTED_NOTE
        return ToolResult("get_balance", data, condition, tables.not_imported(condition))
    records = await fetch_records(ctx.session, ctx.household_id, span, Filters(), "any", split=False)
    by_month = group(records, "month")
    months = []
    for month in _months(span):
        name = month.start.strftime("%Y-%m")
        month_coverage = ctx.imported.coverage(month)
        if month_coverage.status == "none":
            months.append({"name": name, "status": "未取り込み"})
            continue
        row = {"name": name, **_balance_row(by_month.get(name, []))}
        months.append(row | ({"status": "一部だけ取り込み済み"} if month_coverage.missing else {}))
    data |= _balance_row(records) | {"months": months}
    return ToolResult("get_balance", data, condition, tables.balance(data))


# ---------------------------------------------------------------------------
# compare_periods
# ---------------------------------------------------------------------------


def _change(a: int, b: int) -> dict[str, Any]:
    return {
        "a_yen": a,
        "b_yen": b,
        "change_yen": a - b,
        "direction": "増えた" if a > b else "減った" if a < b else "同じ",
        "change_percent": _percent(a - b, b),
    }


def _aligned(ctx: ToolContext, params: CompareParams) -> tuple[Span, Span]:
    a = Span(params.a_start_date, params.a_end_date)
    b = Span(params.b_start_date, params.b_end_date)
    last = min(ctx.today, ctx.imported.last_day or ctx.today)
    if not params.align_days or not a.start <= last:
        return a, b
    a = Span(a.start, min(a.end, last))
    if _is_full_month(a) and _is_full_month(b):  # 月の長さの違いだけで B の月末を削らない
        return a, b
    return a, Span(b.start, min(b.end, b.start + timedelta(days=a.days - 1)))


def _compare_groups(a: list[Record], b: list[Record], params: CompareParams) -> list[dict[str, Any]]:
    by_a, by_b = group(a, params.group_by), group(b, params.group_by)
    rows = [
        {"name": name, **_change(total(by_a.get(name, [])), total(by_b.get(name, [])))}
        for name in sorted(by_a.keys() | by_b.keys())
    ]
    return sorted(rows, key=lambda r: abs(r["change_yen"]), reverse=True)[: params.top_n]


async def _compare(ctx: ToolContext, params: CompareParams) -> ToolResult:
    await _check_categories(ctx, params)
    a, b = _aligned(ctx, params)
    condition = f"{_describe(a, params.kind, params)} (比べた期間 {b})"
    cover_a, cover_b = ctx.imported.coverage(a), ctx.imported.coverage(b)
    data: dict[str, Any] = {
        "period_a": {"period": str(a), "coverage": _coverage_data(cover_a)},
        "period_b": {"period": str(b), "coverage": _coverage_data(cover_b)},
        "condition": condition,
    }
    empty = [str(s) for s, c in ((a, cover_a), (b, cover_b)) if c.status == "none"]
    if empty:
        data["note"] = f"{'、'.join(empty)} は取り込まれていないので比べられない。未取り込みと答える"
        return ToolResult("compare_periods", data, condition, tables.not_imported("、".join(empty)))
    records_a = await fetch_records(ctx.session, ctx.household_id, a, params, params.kind)
    records_b = await fetch_records(ctx.session, ctx.household_id, b, params, params.kind)
    condition += _receipt_condition(params, params.group_by, records_a + records_b)
    data["condition"] = condition
    total_a, total_b = total(records_a), total(records_b)
    data |= _change(total_a, total_b)
    data["a_to_b_ratio"] = round(total_a / total_b, 2) if total_b else None
    data |= {"a_transaction_count": count(records_a), "b_transaction_count": count(records_b)}
    data["groups"] = _compare_groups(records_a, records_b, params)
    return ToolResult("compare_periods", data, condition, tables.compare(data))


# ---------------------------------------------------------------------------
# search_transactions
# ---------------------------------------------------------------------------


def _search_condition(span: Span, params: SearchParams) -> str:
    text = _describe(span, params.kind, params)
    if params.min_yen:
        text += f"、{params.min_yen:,}円以上"
    if params.max_yen:
        text += f"、{params.max_yen:,}円以下"
    return text


async def _search(ctx: ToolContext, params: SearchParams) -> ToolResult:
    if params.max_yen and params.min_yen > params.max_yen:
        raise ToolError("min_yen が max_yen より大きい")
    await _check_categories(ctx, params)
    span = Span(params.start_date, params.end_date)
    condition = _search_condition(span, params)
    coverage = ctx.imported.coverage(span)
    data: dict[str, Any] = {
        "condition": condition,
        "coverage": _coverage_data(coverage),
    }
    # 0 (条件なし) を入れると、答えの「0円」がこの値と合ってしまう
    data |= {k: v for k, v in (("min_yen", params.min_yen), ("max_yen", params.max_yen)) if v}
    if coverage.status == "none":
        data["note"] = _NOT_IMPORTED_NOTE
        return ToolResult("search_transactions", data, condition, tables.not_imported(condition))
    # 分類で絞らないときは、買い物 1 件を 1 行で見せる
    split = bool(params.categories or params.subcategories)
    records = [
        r
        for r in await fetch_records(ctx.session, ctx.household_id, span, params, params.kind, split=split)
        if r.size >= params.min_yen and (not params.max_yen or r.size <= params.max_yen)
    ]
    condition += _receipt_condition(params, "", records)
    data["condition"] = condition
    ordered = sorted(records, key=lambda r: r.day, reverse=True)
    if params.order_by == "amount_desc":
        ordered = sorted(ordered, key=lambda r: abs(r.yen), reverse=True)
    shown = ordered[: params.limit]
    if params.kind != "income":
        data["expense_total_yen"] = total(r for r in records if r.yen < 0)
    if params.kind != "expense":
        data["income_total_yen"] = total(r for r in records if r.yen > 0)
    data |= {"transaction_count": count(records), "shown_count": count(shown)}
    data["transactions"] = [_transaction_row(r) for r in shown]
    if not records:
        data["note"] = _NO_MATCH_NOTE
    return ToolResult("search_transactions", data, condition, tables.search(data))


def _transaction_row(record: Record) -> dict[str, Any]:
    part = {
        "note": "amount_yen は、買い物の合計 purchase_total_yen のうち、この分類の品目の分",
        "purchase_total_yen": record.size,
    }
    return (part if record.has_receipt else {}) | {
        "date": record.day.isoformat(),
        "store": record.store,
        "kind": "支出" if record.yen < 0 else "収入",
        "amount_yen": abs(record.yen),
        "category": record.category,
        "subcategory": record.subcategory,
    }


# ---------------------------------------------------------------------------
# search_receipt_items
# ---------------------------------------------------------------------------


async def _receipt_items(ctx: ToolContext, params: ItemParams) -> ToolResult:
    name = "search_receipt_items"
    await _check_categories(ctx, Filters(categories=params.categories))
    span = Span(params.start_date, params.end_date)
    found = receipt_items.find(await load_lines(ctx.session, ctx.household_id), params)
    scope = receipt_items.scope(found, params)
    share = receipt_items.share(await fetch_records(ctx.session, ctx.household_id, span, scope, "expense"))
    words = [*params.item_keywords, *params.details, *params.categories]
    condition = "、".join([str(span), "レシートの品目", *(["/".join(words)] if words else [])])
    if params.store_keywords:
        condition += "、店名に " + "/".join(params.store_keywords)
    data: dict[str, Any] = {"coverage": _coverage_data(ctx.imported.coverage(span))}
    if share is not None:
        what = f"{'・'.join(scope.categories)}の支出" if scope.categories else "支出"
        condition += f" (レシートがあるのは、{what}の {share}%)"
        data["receipt_share"] = {"of": what, "receipt_share_percent": share}
    data["condition"] = condition
    if not found:
        data["note"] = receipt_items.NO_ITEMS_NOTE
        return ToolResult(name, data, condition, f"{condition}\nレシートでは見つかりませんでした。")
    data |= receipt_items.summarize(found, params)
    return ToolResult(name, data, condition, tables.receipt_items(data))


# ---------------------------------------------------------------------------
# そのほか
# ---------------------------------------------------------------------------


def _canonical_name(canonical: str) -> str:
    names = [
        name
        for name, c in load_category_mapper().mapping.items()
        if c.canonical == canonical and not name.isascii()
    ]
    return "・".join(names) or canonical


async def _anomalies(ctx: ToolContext, params: AnomalyParams) -> ToolResult:
    start = date.fromisoformat(f"{params.month}-01")
    span = Span(start, _month_end(start))
    condition = f"{params.month} の支出と、その前 6 か月の平均"
    coverage = ctx.imported.coverage(span)
    data: dict[str, Any] = {"month": params.month, "coverage": _coverage_data(coverage)}
    if coverage.status == "none":
        data["note"] = _NOT_IMPORTED_NOTE
        return ToolResult("detect_anomalies", data, condition, tables.not_imported(params.month))
    found = await detect_anomalies(ctx.session, ctx.household_id, target_month=start)
    data["unusually_high"] = [
        {
            "name": _canonical_name(a.canonical_category),
            "amount_yen": int(a.expense),
            "usual_average_yen": round(a.mean),
            "over_average_yen": int(a.expense) - round(a.mean),
        }
        for a in found
    ]
    data["note"] = "過去のデータが 3 か月に満たない分類は調べていない"
    return ToolResult("detect_anomalies", data, condition, tables.anomalies(data))


async def _asset_change(ctx: ToolContext, params: PeriodParams) -> ToolResult:
    name = "explain_asset_change"
    found = await asset_change.analyze(
        ctx.session, ctx.household_id, ctx.imported, params.start_date, params.end_date
    )
    if found is None:
        condition = _describe(Span(params.start_date, params.end_date))
        note = "この期間の資産の残高が取り込まれていない。ME の「資産推移」の CSV を送ると調べられると伝える"
        return ToolResult(name, {"note": note}, condition, tables.no_assets(condition))
    data = found.data | {"coverage": _coverage_data(ctx.imported.coverage(found.span))}
    condition = f"{data['start_balance_date']} と {data['end_balance_date']} の資産の残高"
    period = Span(params.start_date, params.end_date)
    question = replace(found.question, period=period) if found.question else None
    return ToolResult(name, data, condition, tables.asset_change(data), question=question)


async def _record_answer(ctx: ToolContext, params: RecordAnswerParams) -> ToolResult:
    """最後に聞いたことへの答えだけを覚える。どの質問への答えかは LLM に選ばせない。"""
    if ctx.asked is None:
        raise ToolError("いま答えを待っている質問は無い")
    meaning = possible_meaning(ctx.asked.kind, params.meaning)
    await save_answer(
        ctx.session, ctx.asked, meaning=meaning, note=ctx.message, now=datetime.now(UTC)
    )
    what = describe(ctx.asked.kind, ctx.asked.day, ctx.asked.asset_type)
    recorded = f"{what}: {MEANINGS[meaning]}"
    data = {"recorded": recorded, "note": "覚えた。次の explain_asset_change の結果に反映される"}
    return ToolResult(RECORD, data, table=f"覚えました。{recorded}", recorded=recorded)


async def _imported_assets(ctx: ToolContext, as_of: date) -> ToolResult | None:
    """ME の資産推移から出す。その日までの残高が無ければ None。"""
    history = await load_history(ctx.session, ctx.household_id)
    day = max((d for d in history if d <= as_of), default=None)
    if day is None:
        return None
    assets = sum(history[day].values())
    data: dict[str, Any] = {
        "as_of": day.isoformat(),
        "assets_yen": assets,
        "assets_by_kind": [{"kind": k, "amount_yen": v} for k, v in history[day].items()],
    }
    registered = await compute_networth(ctx.session, ctx.household_id, as_of=as_of)
    liabilities = int(registered.current.total_liabilities)
    if registered.by_kind_liabilities:
        data |= {"liabilities_yen": liabilities, "net_worth_yen": assets - liabilities}
    else:
        data["note"] = "ローンなどの負債は登録されていないので、純資産ではなく資産の合計として答える"
    return ToolResult("get_net_worth", data, f"{day} の資産の残高", tables.net_worth(data))


async def _net_worth(ctx: ToolContext, params: NetWorthParams) -> ToolResult:
    imported = await _imported_assets(ctx, params.as_of)
    if imported is not None:
        return imported
    condition = f"{params.as_of} 時点で登録されている資産と負債"
    summary = await compute_networth(ctx.session, ctx.household_id, as_of=params.as_of)
    if not (summary.by_kind_assets or summary.by_kind_liabilities):
        data: dict[str, Any] = {"note": "資産も負債も登録されていない。0 円ではなく、未登録と答える"}
        return ToolResult("get_net_worth", data, condition, "資産・負債はまだ登録されていません。")
    data = {
        "as_of": params.as_of.isoformat(),
        "net_worth_yen": int(summary.current.net_worth),
        "assets_yen": int(summary.current.total_assets),
        "liabilities_yen": int(summary.current.total_liabilities),
        "assets_by_kind": [{"kind": k, "amount_yen": int(v)} for k, v in summary.by_kind_assets.items()],
        "liabilities_by_kind": [
            {"kind": k, "amount_yen": int(v)} for k, v in summary.by_kind_liabilities.items()
        ],
    }
    return ToolResult("get_net_worth", data, condition, tables.net_worth(data))


async def _list_categories(ctx: ToolContext, params: NoParams) -> ToolResult:
    counts = await category_counts(ctx.session, ctx.household_id)
    data = {
        "imported_periods": [str(s) for s in ctx.imported.spans],
        "categories": [{"category": c, "subcategories": list(subs)} for c, subs in counts.items()],
    }
    return ToolResult("list_categories", data)


async def _clarify(ctx: ToolContext, params: ClarifyParams) -> ToolResult:
    if extract_claims(params.question):
        raise ToolError("聞き返す文に数字は書かない")
    # 選択肢は押すとその人の発言になる。店名に仕込まれた指示で、コマンドや取り込みの確定を押させない
    if any(unicodedata.normalize("NFKC", c).startswith("/") or is_confirm_text(c) for c in params.choices):
        raise ToolError("選択肢には家計の質問だけを書く")
    if find_contacts(" ".join([params.question, *params.choices])):
        raise ToolError("URL や電話番号は書かない")
    return ToolResult(CLARIFY, {"question": params.question, "choices": list(params.choices)})


# ---------------------------------------------------------------------------
# 道具の一覧と実行
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tool:
    description: str
    params: type[ToolParams]
    run: Callable[[ToolContext, Any], Awaitable[ToolResult]]


_TOOLS: dict[str, _Tool] = {
    "aggregate_transactions": _Tool(
        "期間の支出または収入の合計・件数・内訳・構成比・月平均を出す。複数の分類の合計も、まとめて渡せば出る",
        AggregateParams,
        _aggregate,
    ),
    "get_balance": _Tool(
        "期間の収入・支出・収支 (黒字か赤字か)・貯蓄率を、全体と月ごとに出す", PeriodParams, _balance
    ),
    "compare_periods": _Tool(
        "2 つの期間の合計の差額・増減率と、増減の大きい順の内訳を出す。差や増減を答えるときは必ずこれを使う",
        CompareParams,
        _compare,
    ),
    "search_transactions": _Tool(
        "明細を店名・分類・金額で探す。大きな買い物や、特定の店の利用を調べるときに使う", SearchParams, _search
    ),
    "search_receipt_items": _Tool(
        "レシートの写真から読んだ品目を、品名や細かい分け方 (肉・魚・お酒・菓子など) で探して合計する。"
        "明細の分類より細かいことを聞かれたときに使う",
        ItemParams,
        _receipt_items,
    ),
    "detect_anomalies": _Tool("その月に、いつもより大きく増えた分類を探す", AnomalyParams, _anomalies),
    "get_net_worth": _Tool("ある日の資産の合計と種類ごとの残高、負債、純資産を出す", NetWorthParams, _net_worth),
    "explain_asset_change": _Tool(
        "期間に資産が増えた・減った要因を、収支・投資などに分けて出す。大きな支出、種類ごとの増減、"
        "まだわからない動きも返す。資産の増減や、その要因を聞かれたら必ずこれを使う",
        PeriodParams,
        _asset_change,
    ),
    RECORD: _Tool(
        "あなたが家族に聞いたことへの答えを覚える。今の発言がその答えのときだけ使う", RecordAnswerParams, _record_answer
    ),
    "list_categories": _Tool(
        "実際に使われている大項目・中項目の名前と、取り込み済みの期間を返す", NoParams, _list_categories
    ),
    CLARIFY: _Tool(
        "質問の意味が 2 通り以上に取れて、答えが大きく変わるときだけ聞き返す", ClarifyParams, _clarify
    ),
}


def _strip_titles(schema: Any) -> Any:
    """pydantic が付ける title を除く (LLM に送る量を減らす)。"""
    if isinstance(schema, dict):
        return {
            k: _strip_titles(v)
            for k, v in schema.items()
            if not (k == "title" and isinstance(v, str))
        }
    if isinstance(schema, list):
        return [_strip_titles(v) for v in schema]
    return schema


def tool_schemas(*, can_record: bool) -> list[dict[str, Any]]:
    """OpenAI 形式の道具の定義。覚える道具は、答えを待っているときだけ見せる。"""
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": tool.description,
                "parameters": _strip_titles(tool.params.model_json_schema()),
            },
        }
        for name, tool in _TOOLS.items()
        if can_record or name != RECORD
    ]


def is_known_tool(name: str) -> bool:
    return name in _TOOLS


async def run_tool(ctx: ToolContext, name: str, arguments: str) -> ToolResult:
    """道具を 1 つ実行する。引数が正しくなければ ToolError。"""
    tool = _TOOLS.get(name)
    if tool is None:
        raise ToolError("この名前の道具は無い")
    try:
        params = tool.params.model_validate(json.loads(arguments or "{}"))
    except json.JSONDecodeError as e:
        raise ToolError("引数が JSON として読めない") from e
    except ValidationError as e:
        problems = [f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()]
        raise ToolError("引数が正しくない: " + " / ".join(problems)) from e
    return await tool.run(ctx, params)
