"""読み取った内容の返信と、LINE での直し、直しの学習、精度の集計。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from models.db import Receipt, ReceiptItem
from services import database
from services.receipts import accuracy
from services.receipts.fixes import FixError, parse_fixes
from sqlalchemy import select

from tests.receipt_helpers import output
from tests.test_receipts import _photo, _rows, _say, line, reader  # noqa: F401 (fixture)

TODAY = date(2026, 12, 28)


async def _items() -> list[ReceiptItem]:
    async with database.session_scope() as session:
        return list(await session.scalars(select(ReceiptItem).order_by(ReceiptItem.id)))


# ── 書き方 ──


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3 258円", [("amount", 3, 258)]),
        ("３番は２５８円", [("amount", 3, 258)]),
        ("3. 1,258", [("amount", 3, 1258)]),
        ("3 値引き 30円", [("discount", 3, 30)]),
        ("3 数量 2", [("quantity", 3, 2)]),
        ("3 名前 たまご 10個", [("name", 3, "たまご 10個")]),
        ("3 酒", [("label", 3, (None, None, "お酒"))]),
        ("3 パン", [("label", 3, (None, None, "米・パン・麺"))]),
        ("3 外食", [("label", 3, ("食費", "外食", ""))]),
        ("3 日用品", [("label", 3, ("日用品", "日用品", ""))]),
        ("3 消す", [("remove", 3, None)]),
        ("追加 牛乳 1L 258円", [("add", None, ("牛乳 1L", 258))]),
        ("店名 みどり", [("store", None, "みどり")]),
        ("日付 12/29", [("date", None, date(2025, 12, 29))]),
        ("日付 2026/12/20", [("date", None, date(2026, 12, 20))]),
        ("合計 400円\n支払い PayPay", [("total", None, 400), ("payment", None, "PayPay")]),
    ],
)
def test_fixes_are_understood(text, expected):
    assert [(f.kind, f.position, f.value) for f in parse_fixes(text, TODAY)] == expected


@pytest.mark.parametrize(
    "text",
    ["先月の食費は?", "12月の食費は?", "12 月の食費", "1 週間の食費を教えて", "3 ヶ月前の合計", "合計いくら使った?", "合計 教えて", "ありがとう"],
)
def test_questions_are_not_fixes(text):
    assert parse_fixes(text, TODAY) is None


@pytest.mark.parametrize("text", ["3 なにか", "3 258円\nよくわからない", "日付 2/30\n3 258円", "3 名前 1234-5678-9012", "3 " + "9" * 4900, "追加 牛乳 " + "9" * 4900, "合計 " + "9" * 4900])
def test_unclear_fixes_are_reported(text):
    with pytest.raises(FixError):
        parse_fixes(text, TODAY)


# ── LINE ──


async def test_content_is_shown(line, reader):  # noqa: F811
    items = output()["items"]
    reader.results = [output(items=[items[0] | {"quantity": 2, "detail": "卵・乳製品"}, items[1]])]
    reply = await _photo(line)
    assert reply["text"].splitlines()[2:5] == [
        "1 牛乳 ×2 250円 [卵・乳製品]",
        "2 パン 180円 (値引き 30円) [食料品]",
        "合計 400円 (クレジットカード)",
    ]
    assert reply["buttons"] == ("レシート 合っています 1", "レシート 直す 1")


async def test_fixing_a_misread_receipt(line, reader):  # noqa: F811
    reader.results = [output(total=430)]
    assert "合いません" in (await _photo(line))["text"]
    # 「直す」を押すまでは、直しとして受け取らない
    await _say(line, "2 値引き 0円")
    assert (await _items())[1].discount == 30
    assert "3 258円" in (await _say(line, "レシート 直す 1"))["text"]
    reply = await _say(line, "2 値引き 0円\n2 お酒\n支払い PayPay")
    assert "2 パン 180円 [お酒]" in reply["text"]
    assert "合計 430円 (PayPay)" in reply["text"]
    (row,) = await _rows()
    assert (row.status, row.payments) == ("ok", [{"method": "PayPay", "amount": 430}])
    assert row.original["items"][1]["discount"] == 30
    assert "ありがとうございます" in (await _say(line, "レシート 合っています 1"))["text"]
    assert (await _rows())[0].confirmed_at is not None


async def test_adding_and_removing_items(line, reader):  # noqa: F811
    await _photo(line)
    await _say(line, "レシート 直す")
    reply = await _say(line, "1 消す\n追加 たまご 250円\n2 名前 食パン")
    assert "2 食パン" in reply["text"] and "3 たまご 250円" in reply["text"]
    assert [(i.position, i.name) for i in await _items()] == [(2, "食パン"), (3, "たまご")]
    # 1 つでも合わなければ、何も変えない
    assert "1 番" in (await _say(line, "3 消す\n1 100円"))["text"]
    assert len(await _items()) == 2


async def test_doubtful_receipt_is_not_confirmed(line, reader):  # noqa: F811
    reader.results = [output(total=500, payments=[]), output(is_cut_off=True, time="10:00")]
    await _photo(line)
    assert "合いません" in (await _say(line, "レシート 合っています 1"))["text"]
    assert (await _rows())[0].confirmed_at is None
    # 切れて見えても、合計まで合っていて本人が正しいと言えば使う
    await _photo(line, shade=100)
    await _say(line, "レシート 合っています 2")
    assert [r.status for r in await _rows()] == ["check", "ok"]


async def test_fixing_is_limited_to_my_receipt_and_time(line, reader):  # noqa: F811
    await _photo(line)
    for text in ("レシート 直す 1", "レシート 合っています 1", "レシート 直す"):
        assert "ありません" in (await _say(line, text, user="U_bob"))["text"]
    await _say(line, "レシート 直す 1")
    await _say(line, "1 100円", user="U_bob")
    async with database.session_scope() as session:
        (await session.get(Receipt, 1)).fix_opened_at = datetime.now(UTC) - timedelta(hours=2)
        await session.commit()
    await _say(line, "1 100円")
    assert (await _items())[0].amount == 250


async def test_fixed_labels_are_used_next_time_at_the_same_store(line, reader):  # noqa: F811
    reader.results = [output(), output(time="10:00"), output(store="あおぞら")]
    await _photo(line, shade=10)
    await _say(line, "レシート 直す 1")
    await _say(line, "1 名前 牛乳 1L\n1 飲み物\n1 260円")
    reply = await _photo(line, shade=60)
    assert "1 牛乳 1L 250円 [飲み物]" in reply["text"]
    assert "前に直した内容を使った品: 1" in reply["text"]
    assert "1 牛乳 250円 [食料品]" in (await _photo(line, shade=110))["text"]


# ── 精度 ──


async def test_accuracy_counts_confirmed_receipts_only(line, reader):  # noqa: F811
    reader.results = [output(), output(time="10:00"), output(time="11:00")]
    for n, shade in enumerate((10, 60, 110), start=1):
        await _photo(line, shade=shade)
        if n == 1:
            await _say(line, "レシート 直す 1")
            await _say(line, "1 お酒\n1 240円\n合計 390円")
    await _say(line, "レシート 合っています 1")
    await _say(line, "レシート 合っています 2")
    async with database.session_scope() as session:
        assert await accuracy.past(session) == {1: {"金額", "分類", "合計", "支払い"}, 2: set()}
        reader.results = [output(), output(items=[])]
        assert await accuracy.read_again(session, reader, limit=5) == {2: set(), 1: {"品目の数", "品名", "金額", "合計", "支払い"}}


async def test_reading_again_ignores_the_order_of_added_items(line, reader):  # noqa: F811
    whole = output()
    reader.results = [output(items=whole["items"][1:])]
    await _photo(line)
    await _say(line, "レシート 直す 1")
    await _say(line, "追加 牛乳 250円\n2 食料品")
    await _say(line, "レシート 合っています 1")
    async with database.session_scope() as session:
        reader.results = [whole]
        assert await accuracy.read_again(session, reader, limit=5) == {1: set()}


# ── 直したあとの、同じ買い物の判定 ──


async def test_fixing_the_date_finds_the_same_purchase(line, reader):  # noqa: F811
    reader.results = [output(), output(date="2026-12-19")]
    await _photo(line, shade=10)
    await _photo(line, shade=60)
    await _say(line, "レシート 直す 2")
    reply = await _say(line, "日付 12/20")
    assert "撮り直しですか?" in reply["text"]
    assert reply["buttons"] == ("レシート 撮り直し 2", "レシート 別の買い物 2")
    assert [r.duplicate_of for r in await _rows()] == [None, 1]
    # もう片方を直しても、互いを指さない
    await _say(line, "レシート 直す 1")
    await _say(line, "店名 あおば\n店名 みどりスーパー\n合計 390円")
    assert [r.duplicate_of for r in await _rows()] == [None, 1]


async def test_fixing_the_date_clears_a_wrong_duplicate(line, reader):  # noqa: F811
    reader.results = [output(), output()]
    await _photo(line, shade=10)
    await _photo(line, shade=60)
    assert [r.duplicate_of for r in await _rows()] == [None, 1]
    await _say(line, "レシート 直す 2")
    await _say(line, "日付 12/19")
    assert [r.duplicate_of for r in await _rows()] == [None, None]


async def test_unconfirmed_receipts_are_shown_one_by_one(line, reader):  # noqa: F811
    assert "ありません" in (await _say(line, "レシート 未確認"))["text"]
    reader.results = [output(), output(store="ひかりマート", total=500, payments=[]), output(time="10:00", is_cut_off=True)]
    assert "ほかに" not in (await _photo(line, shade=10))["text"]
    await _photo(line, shade=60)
    reply = await _photo(line, shade=110)
    assert "確かめていないレシートが 2枚" in reply["text"]
    assert reply["buttons"] == ("レシート 合っています 3", "レシート 直す 3", "レシート 未確認")
    await _photo(line, shade=160, user="U_bob")  # ほかの人の分は混ぜない

    reply = await _say(line, "レシート 未確認")
    assert "3枚 あります" in reply["text"] and "・2 番 ひかりマート 12/20 500円 (要確認)" in reply["text"]
    assert "【1 番】" in reply["text"]
    assert reply["buttons"] == ("レシート 合っています 1", "レシート 直す 1", "レシート 未確認 2")
    # 答えると次が出る。合計の合わないものは「合っています」を出さず、飛ばせる
    reply = await _say(line, "レシート 合っています 1")
    assert "あと 2枚" in reply["text"] and "【2 番】" in reply["text"]
    assert reply["buttons"] == ("レシート 直す 2", "レシート 未確認 3")
    reply = await _say(line, "レシート 未確認 3")
    assert "一部が写っていない" in reply["text"]
    assert reply["buttons"] == ("レシート 合っています 3", "レシート 直す 3", "レシート 未確認 2")
    reply = await _say(line, "レシート 合っています 3")
    assert "【2 番】" in reply["text"] and reply["buttons"] == ("レシート 直す 2",)


async def test_unconfirmed_keeps_the_question_about_retaking(line, reader):  # noqa: F811
    await _photo(line, shade=10)
    await _photo(line, shade=60)
    reply = await _say(line, "レシート 未確認 2")
    assert "撮り直しですか" in reply["text"]
    assert reply["buttons"] == ("レシート 撮り直し 2", "レシート 別の買い物 2", "レシート 未確認 1")
