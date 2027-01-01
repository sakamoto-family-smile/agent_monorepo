"""レシートと明細の照らし合わせ。LINE の写真と CSV で、つながるところまで。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from models.db import Receipt
from services.line_client import LineFileEvent
from services.receipts import statement
from services.receipts.matching import amounts
from services.receipts.store_names import is_same_store, normalize

from tests.fixtures.build_sample_csv import build_csv
from tests.receipt_helpers import output
from tests.test_import_service import _row
from tests.test_receipts import _photo, _rows, _say, _send, line, reader  # noqa: F401 (fixture)

DECEMBER = "収入・支出詳細_2026-12-01_2026-12-31.csv"


def _statement(source_id: str, *, amount: int = -400, day: str = "2026/12/20", store: str = "みどりスーパー", **more):
    return _row(source_id, amount, 日付=day, 内容=store, **more)


async def _csv(line, *rows, user: str = "U_alice") -> dict:  # noqa: F811
    line.file_content = build_csv(list(rows))
    event = LineFileEvent("file", user, "rt", "m9", DECEMBER, len(line.file_content))
    return await _send(line, event)


async def _links() -> list[tuple[str | None, str | None]]:
    return [(r.transaction_source_id, r.matched_by) for r in await _rows()]


# ── 店名と金額 ──


@pytest.mark.parametrize(
    ("receipt", "row", "expected"),
    [
        ("みどり 駅前店", "ミドリ駅前店", True),
        ("(株)あおぞら 駅前あおぞら", "駅前アオゾラ", True),
        ("ＡＢＣストア", "abc ストアー/iD", True),
        ("シヨツプ", "ショップ", True),
        ("みどりスーパー", "あかねスーパー", False),
        ("AB", "ABCマート", False),
        ("", "みどり", False),
        ("・・・", "---", False),
    ],
)
def test_store_names(receipt, row, expected):
    assert is_same_store(normalize(receipt), normalize(row)) is expected


@pytest.mark.parametrize(
    ("payments", "expected"),
    [
        ([], {400}),
        ([("クレジットカード", 400)], {400}),
        ([("dポイント", 100), ("PayPay", 300)], {300}),
        ([("ポイント利用", 400)], set()),
    ],
)
def test_amounts_leave_out_points(payments, expected):
    receipt = Receipt(total=400, payments=[{"method": m, "amount": a} for m, a in payments])
    assert amounts(receipt) == expected


# ── 自動でつなぐ ──


@pytest.mark.parametrize("day", ["2026/12/19", "2026/12/20", "2026/12/25"])
async def test_linked_when_the_csv_arrives(line, reader, day):  # noqa: F811
    await _photo(line)
    reply = await _csv(line, _statement("a", day=day), _statement("b", amount=-399))
    assert "新規 2" in reply["text"]
    assert "レシート 1枚 を明細とつなぎました" in reply["text"]
    assert await _links() == [("a", "auto")]


@pytest.mark.parametrize(
    "row",
    [
        {"day": "2026/12/18"},
        {"day": "2026/12/26"},
        {"amount": -401},
        {"amount": 400},
        {"振替": "1"},
        {"計算対象": "0"},
    ],
)
async def test_not_linked_or_asked(line, reader, row):  # noqa: F811
    await _photo(line)
    reply = await _csv(line, _statement("a", **row))
    assert "レシート" not in reply["text"]
    assert await _links() == [(None, None)]


async def test_linked_when_the_photo_arrives_later(line, reader):  # noqa: F811
    await _csv(line, _statement("a"))
    assert "明細: 12/20 みどりスーパー 400円" in (await _photo(line))["text"]
    assert await _links() == [("a", "auto")]


async def test_doubtful_receipt_is_linked_after_fixing(line, reader):  # noqa: F811
    reader.results = [output(total=500, payments=[])]
    await _photo(line)
    await _csv(line, _statement("a"))
    assert await _links() == [(None, None)]
    await _say(line, "レシート 直す 1")
    assert "明細: 12/20" in (await _say(line, "合計 400円"))["text"]
    # 合わなくなる直しをすると外れる
    await _say(line, "2 300円\n合計 520円")
    assert await _links() == [(None, None)]


async def test_same_purchases_in_a_row_are_linked_one_to_one(line, reader):  # noqa: F811
    reader.results = [output(time="9:00"), output(time="9:30"), output(time="9:00", date="2026-12-21")]
    for shade in (10, 20, 30):
        await _photo(line, shade=shade)
    await _csv(line, _statement("c", day="2026/12/21"), _statement("a"), _statement("b"))
    links = await _links()
    assert {source for source, _ in links[:2]} == {"a", "b"}
    assert links[2] == ("c", "auto")


async def test_link_follows_changes_in_the_statement(line, reader):  # noqa: F811
    await _photo(line)
    await _csv(line, _statement("a"))
    # 分類が変わっても残る
    await _csv(line, _statement("a", 大項目="日用品"))
    assert await _links() == [("a", "auto")]
    reply = await _csv(line, _statement("a", amount=-500))
    assert "レシート 1枚 のつながりを外しました" in reply["text"]
    assert await _links() == [(None, None)]
    # 消えて、別の ID で載り直した
    await _csv(line, _statement("a"))
    reply = await _csv(line, _statement("b"))
    assert "外しました" not in reply["text"]
    assert await _links() == [("b", "auto")]


# ── 聞く ──


async def test_question_and_learning_the_store(line, reader):  # noqa: F811
    await _photo(line)
    reader.results = [output(date="2026-12-22")]
    await _photo(line, shade=10)
    rows = [_statement("a", store="ミドリHD"), _statement("x", store="あかね書店"), _statement("b", day="2026/12/22", store="ミドリHD")]
    reply = await _csv(line, *rows)
    assert "【1 番】" in reply["text"] and "【2 番】" not in reply["text"]
    assert reply["buttons"] == ("レシート 明細 1-1", "レシート 明細 1-2", "レシート 明細 1-3", "レシート この中に無い 1-3")
    number = next(n for n in (1, 2, 3) if f"{n}. 12/20 ミドリHD" in reply["text"])
    # 送った人でなくても答えられる。覚えた店名で、もう 1 枚も決まる
    reply = await _say(line, f"レシート 明細 1-{number}", user="U_bob")
    assert "つなぎました" in reply["text"]
    assert await _links() == [("a", "user"), ("b", "auto")]
    assert "もうつながっています" in (await _say(line, "レシート 明細 1-1"))["text"]


async def test_none_of_them_is_not_asked_again(line, reader):  # noqa: F811
    await _photo(line)
    await _csv(line, _statement("a", store="あかね書店"))
    assert "また調べます" in (await _say(line, "レシート この中に無い 1-1"))["text"]
    reply = await _say(line, "レシート 明細")
    assert "まだ明細が見つからない: 1枚" in reply["text"] and reply["buttons"] == ()
    reply = await _csv(line, _statement("a", store="あかね書店"), _statement("b", store="あかね薬局"))
    assert "2. 12/20 あかね薬局" in reply["text"] and "あかね書店" not in reply["text"]


async def test_old_buttons_keep_their_meaning(line, reader):  # noqa: F811
    await _photo(line)
    rows = [_statement("a", store="あかね書店"), _statement("b", day="2026/12/22", store="あかね薬局")]
    await _csv(line, *rows)
    # 日付の早い明細が増えても、前の番号は変わらない
    reply = await _csv(line, *rows, _statement("c", day="2026/12/19", store="あかね食堂"))
    assert "1. 12/20 あかね書店" in reply["text"] and "3. 12/19 あかね食堂" in reply["text"]
    # 前の「無い」は、そのとき見せた 2 件だけに効く
    reply = await _say(line, "レシート この中に無い 1-2")
    assert reply["buttons"] == ("レシート 明細 1-3", "レシート この中に無い 1-3")
    await _say(line, "レシート 明細 1-3")
    assert await _links() == [("c", "user")]


async def test_wrong_link_can_be_taken_off(line, reader):  # noqa: F811
    await _photo(line)
    await _csv(line, _statement("a"))
    assert "外しました" in (await _say(line, "レシート 外す 1"))["text"]
    await _csv(line, _statement("a"), _statement("z", amount=-1))
    assert await _links() == [(None, None)]
    assert "つながっていません" in (await _say(line, "レシート 外す 1"))["text"]


async def test_outdated_or_unknown_answers_change_nothing(line, reader):  # noqa: F811
    await _photo(line)
    await _csv(line, _statement("a", store="あかね書店"))
    for text in ("レシート 明細 1-0", "レシート 明細 1-5"):
        assert "もう選べません" in (await _say(line, text))["text"]
    for text in ("レシート 明細 9-1", "レシート この中に無い 9-1"):
        assert "見つかりません" in (await _say(line, text))["text"]
    await _csv(line, _statement("a", amount=-401, store="あかね書店"))
    assert "もう選べません" in (await _say(line, "レシート 明細 1-1"))["text"]
    assert await _links() == [(None, None)]


async def test_asked_after_the_last_confirmation(line, reader):  # noqa: F811
    await _csv(line, _statement("a", store="あかね書店"))
    reply = await _photo(line)
    assert "レシート 明細 1-1" not in reply["buttons"]
    reply = await _say(line, "レシート 合っています 1")
    assert reply["buttons"] == ("レシート 明細 1-1", "レシート この中に無い 1-1")


async def test_overview_lists_receipts_without_a_statement(line, reader):  # noqa: F811
    today = date.today()
    reader.results = [output(date=str(today - timedelta(days=46))), output(date=str(today - timedelta(days=45)))]
    await _photo(line)
    await _photo(line, shade=10)
    text = (await _say(line, "レシート 明細"))["text"]
    assert "つながっているレシート: 0枚" in text
    before, missing = text.split("明細なし (現金など): 1枚")
    assert "・2 番" in before and "・1 番" in missing


async def test_import_result_is_returned_even_if_matching_fails(line, reader, monkeypatch):  # noqa: F811
    async def broken(*args):
        raise RuntimeError

    await _photo(line)
    monkeypatch.setattr(statement, "rematch", broken)
    reply = await _csv(line, _statement("a"))
    assert "新規 1" in reply["text"] and "レシート" not in reply["text"]


# ── 品目の無い売上票 ──


async def test_slip_without_items_asks_only_the_category(line, reader):  # noqa: F811
    slip = output(items=[], store="ホテルみどり", total=9000, payments=[{"method": "クレジットカード", "amount": 9000}])
    reader.results = [slip, slip | {"date": "2026-12-25"}]
    await _csv(line, _statement("a", amount=-9000, store="ホテルミドリ"))
    reply = await _photo(line)
    assert "1 (品目なし) 9,000円" in reply["text"] and "撮って" not in reply["text"]
    assert reply["buttons"][0] == "レシート 分類 1 外食"
    assert "レシート 合っています 1" not in reply["buttons"]
    assert all(len(b) <= 20 for b in reply["buttons"])
    assert (await _rows())[0].status == "check"

    reply = await _say(line, "レシート 分類 1 なにか")
    assert "ありません" in reply["text"] and reply["buttons"]
    assert "ありません" in (await _say(line, "レシート 分類 1 消す"))["text"]
    reply = await _say(line, "レシート 分類 1 その他趣味・娯楽")
    assert "[その他趣味・娯楽]" in reply["text"] and "明細: 12/20" in reply["text"]
    assert "決まっています" in (await _say(line, "レシート 分類 1 外食"))["text"]
    # 次に同じ店の売上票が来たら、聞かない
    assert "[その他趣味・娯楽]" in (await _photo(line, shade=10))["text"]
    assert [r.status for r in await _rows()] == ["ok", "ok"]


async def test_cut_off_photo_without_items_asks_for_another_photo(line, reader):  # noqa: F811
    reader.results = [output(items=[], is_cut_off=True)]
    assert "もう一度撮って" in (await _photo(line))["text"]
    # あとから見ても、品目なしの 1 行にはしない
    reply = await _say(line, "レシート 未確認")
    assert "品目が読めません" in reply["text"]
    assert not any("分類" in b for b in reply["buttons"])
