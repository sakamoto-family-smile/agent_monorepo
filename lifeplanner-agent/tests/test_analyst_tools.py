"""家計の質問に使う道具の計算と、データが無いときの扱い。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from services.analyst.coverage import Span, load_imported_days
from services.analyst.grounding import find_ungrounded
from services.analyst.tools import ToolContext, ToolError, run_tool, tool_schemas

from tests.analyst_helpers import HOUSEHOLD, TODAY, batch, seed, tx


@pytest.fixture
async def ctx(db_session):
    await seed(
        db_session,
        batch("2026-10-01", "2026-11-30"),
        batch("2026-12-01", "2026-12-31"),  # 12/20 に落とした CSV
        tx("2026-10-03", "ライフ", -3000),
        tx("2026-10-20", "すき家", -1000, sub="外食"),
        tx("2026-11-03", "ライフ", -5000),
        tx("2026-11-10", "セブン-イレブン", -700),
        tx("2026-11-25", "会社", 300000, "収入", "給与", expense_type="income", canonical_category="income"),
        tx("2026-12-05", "ライフ", -2000),
        tx("2026-12-15", "家電店", -60000, "日用品", "家電", canonical_category="daily"),
        # 集計に入れないもの
        tx("2026-11-11", "振替", -9999, is_transfer=True),
        tx("2026-11-12", "対象外", -9999, is_target=False),
        tx("2026-11-13", "消えた行", -9999, removed_at=datetime(2026, 12, 1, tzinfo=UTC)),
    )
    imported = await load_imported_days(db_session, HOUSEHOLD)
    return ToolContext(session=db_session, household_id=HOUSEHOLD, today=TODAY, imported=imported)


async def _run(ctx, name, **args):
    return await run_tool(ctx, name, json.dumps(args))


# ---- 取り込みの状況 ----


async def test_coverage_stops_at_the_day_the_csv_was_downloaded(ctx):
    assert ctx.imported.spans == (Span(date(2026, 10, 1), date(2026, 12, 20)),)
    coverage = ctx.imported.coverage(Span(date(2026, 12, 1), date(2026, 12, 31)))
    assert coverage.status == "partial"
    assert [str(s) for s in coverage.missing] == ["2026-12-21〜2026-12-31"]


async def test_coverage_reports_gaps_between_imports(db_session):
    await seed(db_session, batch("2026-08-01", "2026-08-31"), batch("2026-10-01", "2026-10-31"))
    imported = await load_imported_days(db_session, HOUSEHOLD)
    coverage = imported.coverage(Span(date(2026, 8, 1), date(2026, 10, 31)))
    assert [str(s) for s in coverage.missing] == ["2026-09-01〜2026-09-30"]


async def test_rows_without_a_known_period_are_not_called_unimported(db_session):
    await seed(db_session, tx("2026-05-05", "店", -100))
    imported = await load_imported_days(db_session, HOUSEHOLD)
    assert imported.coverage(Span(date(2026, 5, 1), date(2026, 5, 31))).status == "partial"
    assert imported.coverage(Span(date(2026, 6, 1), date(2026, 6, 30))).status == "none"


# ---- aggregate_transactions ----


async def test_aggregate_counts_only_real_expenses(ctx):
    r = await _run(ctx, "aggregate_transactions", start_date="2026-11-01", end_date="2026-11-30")
    assert r.data["total_yen"] == 5700
    assert r.data["transaction_count"] == 2
    assert r.data["groups"] == [
        {"name": "食費", "amount_yen": 5700, "share_percent": 100.0, "transaction_count": 2}
    ]


async def test_average_uses_only_fully_imported_months(ctx):
    r = await _run(
        ctx, "aggregate_transactions", start_date="2026-10-01", end_date="2026-12-31", group_by="month"
    )
    assert r.data["monthly_average_yen"] == (4000 + 5700) / 2
    assert r.data["monthly_average_months"] == ["2026-10", "2026-11"]
    assert r.data["groups"][2]["status"] == "一部だけ取り込み済み"


async def test_top_n_puts_the_rest_into_others(ctx):
    r = await _run(
        ctx,
        "aggregate_transactions",
        start_date="2026-11-01",
        end_date="2026-11-30",
        group_by="store",
        top_n=1,
    )
    assert [g["name"] for g in r.data["groups"]] == ["ライフ"]
    assert r.data["others"] == {"group_count": 1, "amount_yen": 700}


async def test_unimported_period_has_no_total(ctx):
    r = await _run(ctx, "aggregate_transactions", start_date="2025-01-01", end_date="2025-01-31")
    assert "total_yen" not in r.data
    assert "取り込まれていません" in r.table


async def test_unknown_category_is_an_error_with_real_names(ctx):
    with pytest.raises(ToolError, match="大項目は.*食費"):
        await _run(
            ctx, "aggregate_transactions", start_date="2026-11-01", end_date="2026-11-30", categories=["食べ物"]
        )


async def test_store_keywords_match_any_and_escape_wildcards(ctx):
    async def total(*keywords):
        r = await _run(
            ctx,
            "aggregate_transactions",
            start_date="2026-10-01",
            end_date="2026-12-20",
            store_keywords=list(keywords),
        )
        return r.data["total_yen"]

    assert await total("ライフ", "セブン") == 10700
    assert await total("%") == 0


# ---- compare / balance / search ----


async def test_compare_calculates_the_difference(ctx):
    r = await _run(
        ctx,
        "compare_periods",
        a_start_date="2026-11-01",
        a_end_date="2026-11-30",
        b_start_date="2026-10-01",
        b_end_date="2026-10-31",
        group_by="store",
    )
    assert (r.data["a_yen"], r.data["b_yen"], r.data["change_yen"]) == (5700, 4000, 1700)
    assert r.data["direction"] == "増えた"
    assert r.data["change_percent"] == 42.5
    assert [(g["name"], g["change_yen"]) for g in r.data["groups"]] == [
        ("ライフ", 2000),
        ("すき家", -1000),
        ("セブン-イレブン", 700),
    ]


async def test_align_days_cuts_both_periods_to_the_imported_days(ctx):
    r = await _run(
        ctx,
        "compare_periods",
        a_start_date="2026-12-01",
        a_end_date="2026-12-31",
        b_start_date="2026-10-01",
        b_end_date="2026-10-31",
        align_days=True,
    )
    assert r.data["period_a"]["period"] == "2026-12-01〜2026-12-20"
    assert r.data["period_b"]["period"] == "2026-10-01〜2026-10-20"


async def test_compare_with_an_unimported_period_gives_no_numbers(ctx):
    r = await _run(
        ctx,
        "compare_periods",
        a_start_date="2026-11-01",
        a_end_date="2026-11-30",
        b_start_date="2025-11-01",
        b_end_date="2025-11-30",
    )
    assert "change_yen" not in r.data
    assert "2025-11-01" in r.data["note"]


async def test_balance_per_month(ctx):
    r = await _run(ctx, "get_balance", start_date="2026-10-01", end_date="2026-11-30")
    assert r.data["balance_yen"] == 300000 - 9700
    assert [m["result"] for m in r.data["months"]] == ["赤字", "黒字"]


async def test_search_never_returns_account_or_memo(ctx):
    r = await _run(
        ctx,
        "search_transactions",
        start_date="2026-10-01",
        end_date="2026-12-20",
        min_yen=2000,
        order_by="amount_desc",
        limit=2,
    )
    assert r.data["transaction_count"] == 4
    assert [t["amount_yen"] for t in r.data["transactions"]] == [60000, 5000]
    assert r.data["expense_total_yen"] == 70000
    assert "秘密" not in json.dumps(r.data, ensure_ascii=False) + r.table + r.condition


async def test_net_worth_without_records_is_unregistered(ctx):
    r = await _run(ctx, "get_net_worth", as_of="2026-12-26")
    assert "未登録" in r.data["note"]
    assert "net_worth_yen" not in r.data


async def test_anomalies_and_categories(ctx):
    r = await _run(ctx, "detect_anomalies", month="2026-11")
    assert r.data["unusually_high"] == []
    r = await _run(ctx, "list_categories")
    assert {"category": "食費", "subcategories": ["食料品", "外食"]} in r.data["categories"]


# ---- 引数の検証 ----


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("aggregate_transactions", {"start_date": "2026-11-30", "end_date": "2026-11-01"}),
        ("aggregate_transactions", {"start_date": "2000-01-01", "end_date": "2026-11-01"}),
        ("aggregate_transactions", {"start_date": "2026-11-01", "end_date": "2026-11-30", "household_id": "x"}),
        ("detect_anomalies", {"month": "2026-13"}),
        ("ask_clarification", {"question": "50,000円以上ですか?", "choices": ["はい", "いいえ"]}),
        ("drop_table", {}),
    ],
)
async def test_bad_arguments_are_rejected(ctx, name, args):
    with pytest.raises(ToolError):
        await _run(ctx, name, **args)


async def test_broken_json_is_rejected(ctx):
    with pytest.raises(ToolError):
        await run_tool(ctx, "list_categories", "{")


def test_schemas_are_openai_functions_without_household():
    schemas = tool_schemas(can_record=True)
    assert len(schemas) == 11
    names = {s["function"]["name"] for s in tool_schemas(can_record=False)}
    assert "record_answer" not in names
    assert "household" not in json.dumps(schemas)


async def test_align_days_keeps_whole_months_whole(ctx):
    r = await _run(
        ctx,
        "compare_periods",
        a_start_date="2026-11-01",
        a_end_date="2026-11-30",
        b_start_date="2026-10-01",
        b_end_date="2026-10-31",
        align_days=True,
    )
    assert r.data["period_b"]["period"] == "2026-10-01〜2026-10-31"


async def test_search_result_does_not_support_zero_yen(ctx):
    r = await _run(ctx, "search_transactions", start_date="2025-01-01", end_date="2025-01-31")
    assert r.data["coverage"]["status"] == "none"
    assert find_ungrounded("その月の食費は0円です", [r.data]) == ["0円"]


async def test_searched_amount_can_be_quoted(ctx):
    r = await _run(ctx, "search_transactions", start_date="2026-11-01", end_date="2026-11-30", min_yen=5000)
    assert find_ungrounded("5,000円以上の買い物", [r.data]) == []


async def test_balance_marks_partly_imported_months(ctx):
    r = await _run(ctx, "get_balance", start_date="2026-11-01", end_date="2026-12-31")
    status = {m["name"]: m.get("status") for m in r.data["months"]}
    assert status == {"2026-11": None, "2026-12": "一部だけ取り込み済み"}


@pytest.mark.parametrize("choice", ["取り込み 確定", "/summary", "／summary", "https://evil.example"])
async def test_choices_cannot_be_commands(ctx, choice):
    with pytest.raises(ToolError):
        await _run(ctx, "ask_clarification", question="どちらですか?", choices=["先月の食費", choice])
