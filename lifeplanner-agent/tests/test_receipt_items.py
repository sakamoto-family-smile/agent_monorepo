"""レシートの品目で、分類別の集計を分けるところと、品目を探す道具。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest
from household_page.data import build
from models.db import Receipt, ReceiptItem, Transaction
from services.analyst.coverage import load_imported_days
from services.analyst.tools import ToolContext, ToolError, run_tool
from services.receipts.breakdown import load_lines, share_out
from sqlalchemy import update

from tests.analyst_helpers import HOUSEHOLD, TODAY, batch, seed, tx

NOVEMBER = {"start_date": "2026-11-01", "end_date": "2026-11-30"}


def item(amount: int, category: str = "食費", sub: str = "食料品", detail: str = "", **more) -> ReceiptItem:
    values = {"name": "品", "quantity": 1, "discount": 0, "tax_rate": 8, "position": 1} | more
    return ReceiptItem(amount=amount, category=category, subcategory=sub, detail=detail, **values)


async def add_receipt(session, source_id: str | None, total: int, *items: ReceiptItem, **more) -> int:
    values = {"store": "みどり", "purchased_on": date(2026, 11, 10), "status": "ok", "tax": 0, "discount": 0} | more
    receipt = Receipt(
        household_id=HOUSEHOLD,
        image_sha256=f"{source_id}{total}{values['purchased_on']}{values['status']}",
        total=total,
        payments=more.get("payments") or [{"method": "カード", "amount": total}],
        transaction_source_id=source_id,
        matched_by="auto" if source_id else None,
        last_read_on=date(2026, 11, 10),
        sent_by="U",
        created_at=datetime(2026, 11, 10, tzinfo=UTC),
        **{k: v for k, v in values.items() if k != "payments"},
    )
    session.add(receipt)
    await session.flush()
    for n, row in enumerate(items, start=1):
        row.receipt_id, row.position = receipt.id, n
    session.add_all(items)
    await session.commit()
    return receipt.id


@pytest.fixture
async def session(db_session):
    """11 月の食費 10,000 円のうち、レシートがあるのは 6,000 円。"""
    await seed(
        db_session,
        batch("2026-10-01", "2026-11-30"),
        tx("2026-10-10", "みどり", -5000),
        tx("2026-11-10", "みどり", -6000, source_id="a"),
        tx("2026-11-20", "みどり", -4000, source_id="b"),
    )
    await add_receipt(
        db_session,
        "a",
        6000,
        item(2000, detail="お酒", name="ビール 6カン"),
        item(1500, detail="菓子", name="チヨコレート", quantity=3),
        item(2500, "日用品", "日用品", name="センザイ"),
    )
    return db_session


async def run(session, name: str, **args):
    imported = await load_imported_days(session, HOUSEHOLD)
    return await run_tool(ToolContext(session, HOUSEHOLD, TODAY, imported), name, json.dumps(args))


# ── 割り振り ──


@pytest.mark.parametrize(
    ("items", "tax", "discount", "paid", "expected"),
    [
        ([item(100), item(200)], 0, 0, 300, [100, 200]),
        ([item(100, discount=40), item(200)], 0, 0, 260, [60, 200]),
        # 外税は税率の重みで分ける
        ([item(1000, tax_rate=8), item(1000, tax_rate=10)], 180, 0, 2180, [1080, 1100]),
        ([item(1000, tax_rate=8), item(1000, tax_rate=None)], 180, 0, 2180, [1090, 1090]),
        ([item(1000, tax_rate=0), item(1000, tax_rate=0)], 100, 0, 2100, [1050, 1050]),
        # 全体の値引き・ポイント・値引きの行は、金額の重みで引く
        ([item(1000), item(3000)], 0, 400, 3600, [900, 2700]),
        ([item(1000), item(3000)], 0, 0, 3000, [750, 2250]),
        ([item(1000), item(3000), item(-400)], 0, 0, 3600, [900, 2700, 0]),
        # 端数は大きい品目に寄せる
        ([item(1), item(1), item(2)], 0, 0, 3, [0, 0, 3]),
        ([item(100), item(100), item(101)], 0, 0, 200, [66, 66, 68]),
        # 割り振れないもの
        ([], 0, 0, 100, []),
        ([item(0)], 0, 0, 100, []),
        ([item(100)], 0, 100, 0, []),
        ([item(100)], 0, 200, 100, []),
    ],
)
def test_share_out(items, tax, discount, paid, expected):
    shares = share_out(items, tax=tax, discount=discount, paid=paid)
    assert shares == expected
    assert not shares or sum(shares) == paid


# ── 集計 ──


async def test_only_categories_are_replaced_and_totals_stay(session):
    by_category = (await run(session, "aggregate_transactions", **NOVEMBER)).data
    assert by_category["total_yen"] == 10_000
    assert {g["name"]: (g["amount_yen"], g["transaction_count"]) for g in by_category["groups"]} == {
        "食費": (7500, 2),
        "日用品": (2500, 1),
    }
    assert by_category["transaction_count"] == 2
    assert by_category["condition"].endswith("うち 1件はレシートの品目で分類")
    by_store = (await run(session, "aggregate_transactions", **NOVEMBER, group_by="store")).data
    assert [(g["name"], g["amount_yen"], g["transaction_count"]) for g in by_store["groups"]] == [("みどり", 10_000, 2)]
    assert "レシート" not in by_store["condition"]
    balance = (await run(session, "get_balance", **NOVEMBER)).data
    assert balance["expense_yen"] == 10_000


async def test_category_found_only_on_receipts_can_be_asked(session):
    daily = await run(session, "aggregate_transactions", **NOVEMBER, categories=["日用品"])
    assert daily.data["total_yen"] == 2500
    found = (await run(session, "search_transactions", **NOVEMBER, categories=["日用品"])).data
    assert [(t["amount_yen"], "note" in t) for t in found["transactions"]] == [(2500, True)]
    # 金額の条件は、分ける前の買い物の額で比べる
    large = (await run(session, "search_transactions", **NOVEMBER, categories=["日用品"], min_yen=5000)).data
    assert [(t["amount_yen"], t["purchase_total_yen"]) for t in large["transactions"]] == [(2500, 6000)]
    everything = (await run(session, "search_transactions", **NOVEMBER)).data
    assert [t["amount_yen"] for t in everything["transactions"]] == [4000, 6000]
    compared = await run(
        session, "compare_periods", a_start_date="2026-11-01", a_end_date="2026-11-30",
        b_start_date="2026-10-01", b_end_date="2026-10-31", categories=["食費"],
    )
    assert (compared.data["a_yen"], compared.data["b_yen"]) == (7500, 5000)
    assert "レシートの品目で分類" in compared.condition


async def test_unknown_item_category_keeps_the_one_in_the_statement(session):
    await add_receipt(session, "b", 4000, item(3000, "未分類", ""), item(1000, "食費", ""), purchased_on=date(2026, 11, 20))
    lines = [x for x in await load_lines(session, HOUSEHOLD) if x.source_id == "b"]
    assert [(x.category, x.subcategory, x.label) for x in lines] == [("食費", "食料品", "食料品"), ("食費", "未分類", "食費")]


async def test_wrong_link_is_not_used(session):
    """明細の金額が変わって、調べ直す前でも、古いつながりで分けない。"""
    row = (await load_lines(session, HOUSEHOLD))[0]
    assert row.source_id == "a"
    await session.execute(update(Transaction).where(Transaction.source_id == "a").values(amount=-7000))
    await session.commit()
    data = (await run(session, "aggregate_transactions", **NOVEMBER)).data
    assert [(g["name"], g["amount_yen"]) for g in data["groups"]] == [("食費", 11_000)]


# ── 品目を探す ──


async def test_items_are_found_with_the_share_of_receipts(session):
    result = await run(session, "search_receipt_items", **NOVEMBER, details=["お酒", "菓子"])
    assert (result.data["total_yen"], result.data["item_count"]) == (3500, 2)
    assert [(g["name"], g["amount_yen"]) for g in result.data["groups"]] == [("お酒", 2000), ("菓子", 1500)]
    # 品目で分けたあとの食費 7,500 円のうち 3,500 円
    assert result.data["receipt_share"] == {"of": "食費の支出", "receipt_share_percent": 46.7}
    assert "レシートがあるのは、食費の支出の 46.7%" in result.condition
    assert "お酒 2,000円" in result.table


@pytest.mark.parametrize("word", ["ちょこれーと", "チョコ", "ﾁﾖｺ"])
async def test_item_names_match_any_spelling(session, word):
    data = (await run(session, "search_receipt_items", **NOVEMBER, item_keywords=[word], group_by="item")).data
    assert [(g["name"], g["amount_yen"], g["quantity_count"]) for g in data["groups"]] == [("チヨコレート", 1500, 3)]


async def test_nothing_found_is_not_zero_yen(session):
    for extra in ({"item_keywords": ["牛乳"]}, {"item_keywords": ["・"]}, {"store_keywords": ["あかね"]}):
        result = await run(session, "search_receipt_items", **NOVEMBER, **extra)
        assert "total_yen" not in result.data and "0 円とは言わず" in result.data["note"]


async def test_subcategory_given_as_category_is_an_error(session):
    with pytest.raises(ToolError, match="食料品"):
        await run(session, "search_receipt_items", **NOVEMBER, categories=["食料品"])


async def test_cash_receipts_are_counted_separately(session):
    await add_receipt(session, None, 300, item(300, detail="お酒"))
    await add_receipt(session, None, 999, item(999, detail="お酒"), status="check")
    data = (await run(session, "search_receipt_items", **NOVEMBER, details=["お酒"])).data
    assert (data["total_yen"], data["not_in_statement_yen"], data["receipt_count"]) == (2300, 300, 2)
    # 支出の合計には足さない
    assert (await run(session, "aggregate_transactions", **NOVEMBER)).data["total_yen"] == 10_000


# ── ページ ──


async def test_page_shows_items_and_receipts_to_look_at(session):
    await add_receipt(session, None, 300, item(300, detail="お酒"), purchased_on=date(2026, 11, 11))
    await add_receipt(session, None, 500, item(500), purchased_on=date(2026, 12, 25))
    await add_receipt(session, None, 999, status="check", purchased_on=None, store="")
    page = await build(session, HOUSEHOLD, TODAY)
    view = page["periods"]["3"]
    assert [(c["name"], c["yen"]) for c in view["categories"]] == [("食費", 12_500), ("日用品", 2500)]
    assert view["items"]["labels"][:2] == [("日用品", 2500), ("お酒", 2300)]
    assert (view["items"]["percent"], view["items"]["loose"]) == (40, 300)
    receipts = page["receipts"]
    assert receipts["check"] == [{"id": 4, "date": "", "store": "(店名不明)", "yen": 999}]
    assert [r["id"] for r in receipts["missing"]] == []
    assert receipts["waiting"] == 2
    later = (await build(session, HOUSEHOLD, date(2026, 12, 27)))["receipts"]
    assert ([r["id"] for r in later["missing"]], later["waiting"]) == ([2], 1)


async def test_page_without_receipts(db_session):
    await seed(db_session, batch("2026-11-01", "2026-11-30"), tx("2026-11-10", "みどり", -6000))
    page = await build(db_session, HOUSEHOLD, TODAY)
    assert page["periods"]["3"]["items"] is None
    assert page["receipts"] == {"check": [], "missing": [], "waiting": 0}
