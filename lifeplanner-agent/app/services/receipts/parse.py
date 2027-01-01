"""読み取りの結果 (LLM の JSON) を確かめて、保存できる形にする。LLM の返した値は信用しない。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any

from services.receipts.categories import CATEGORIES, DETAILS, FALLBACK

MAX_ITEMS = 200
MAX_PAYMENTS = 10
MAX_TEXT = 100
MAX_RAW_TEXT = 500  # 長い文字列で正規表現が遅くならないように
MAX_YEN = 10_000_000
NO_NAME = "(品名なし)"
# カードの売上票など、品目の載っていないもの。合計だけの 1 行にして、分類は人に聞く
WHOLE = "(品目なし)"
MAX_AGE = timedelta(days=400)
TAX_RATES = (0, 8, 10)
CUT_OFF = "レシートの一部が写っていないようです"
NO_ITEMS = "品目が載っていないので、何の支払いかわかりません"

# 会員番号・カード番号・電話番号など。03(1234)5678 のような区切りや、見えない文字が挟まっていても消す。
# 伏せ字 (****1234) の残りも消す。XXXL のような品名は残す
_LONG_NUMBER = re.compile(r"\(?\d(?:[\W_ー]{0,3}\d){7,}|[*●○#]{3,}[\W_ー\d]*|[Xx]{3,}[\W_ー]{0,3}\d[\W_ー\d]*")
_TIME = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


class OutputError(ValueError):
    """返ってきた JSON の形が違う。文に中身を入れない。"""


@dataclass(frozen=True)
class ReadItem:
    name: str
    amount: int  # 値引き前
    quantity: int = 1
    discount: int = 0
    tax_rate: int | None = None
    category: str = FALLBACK
    subcategory: str = ""
    detail: str = ""
    position: int = 0  # LINE に出す番号
    read_name: str = ""  # 写真のとおりの品名。人が足した品は空


@dataclass(frozen=True)
class ReadReceipt:
    store: str
    purchased_on: date | None
    purchased_time: str  # HH:MM。無ければ空
    total: int | None
    tax: int  # 外税のときだけ。内税なら 0
    discount: int  # レシート全体への値引き
    payments: tuple[tuple[str, int], ...]
    items: tuple[ReadItem, ...]
    is_cut_off: bool
    read_store: str = ""  # 写真のとおりの店名

    @property
    def items_total(self) -> int:
        return sum(i.amount - i.discount for i in self.items) - self.discount + self.tax


def clean(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = _LONG_NUMBER.sub("", unicodedata.normalize("NFKC", value[:MAX_RAW_TEXT]))
    return " ".join(text.split())[:MAX_TEXT]


def _yen(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > MAX_YEN:
        return None
    return value


def _required_yen(value: Any) -> int:
    yen = _yen(value)
    if yen is None:
        raise OutputError("amount")
    return yen


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _time(value: Any) -> str:
    found = _TIME.fullmatch(value) if isinstance(value, str) else None
    return f"{int(found[1]):02d}:{found[2]}" if found else ""


def _list(data: Mapping[str, Any], key: str, limit: int) -> list[Mapping[str, Any]]:
    rows = data.get(key)
    if not isinstance(rows, list) or len(rows) > limit or not all(isinstance(r, Mapping) for r in rows):
        raise OutputError(key)
    return rows


def _item(position: int, row: Mapping[str, Any]) -> ReadItem:
    name = clean(row.get("name")) or NO_NAME
    category = row.get("category")
    category = category if category in CATEGORIES else FALLBACK
    subcategory, detail = row.get("subcategory"), row.get("detail")
    quantity = _yen(row.get("quantity"))
    return ReadItem(
        name=name,
        amount=_required_yen(row.get("amount")),
        quantity=quantity if quantity and quantity > 0 else 1,
        discount=abs(_yen(row.get("discount")) or 0),
        tax_rate=row["tax_rate"] if row.get("tax_rate") in TAX_RATES else None,
        category=category,
        subcategory=subcategory if subcategory in CATEGORIES[category] else "",
        detail=detail if detail in DETAILS else "",
        position=position,
        read_name=name,
    )


def _with_printed_tax(read: ReadReceipt, printed: int) -> ReadReceipt:
    """税抜の品目の下に、税をカッコ書きにする店がある。印字の税を足すとちょうど合計になるなら、外税とみなす。"""
    if read.tax or read.items_total + printed != read.total:
        return read
    return replace(read, tax=printed)


def with_whole_item(read: ReadReceipt) -> ReadReceipt:
    """品目が 1 つも無ければ、合計と同じ額の 1 行を入れる。切れている写真は、撮り直してもらうので入れない。"""
    if read.items or read.is_cut_off or not read.total or read.total < 0:
        return read
    whole = ReadItem(name=WHOLE, amount=read.total - read.tax + read.discount, position=1, read_name=WHOLE)
    return replace(read, items=(whole,))


def needs_label(read: ReadReceipt) -> bool:
    return any(i.name == WHOLE and i.category == FALLBACK for i in read.items)


def parse_output(data: Any) -> ReadReceipt | None:
    """レシートでなければ None。"""
    if not isinstance(data, Mapping) or not isinstance(data.get("is_receipt"), bool):
        raise OutputError("shape")
    if not data["is_receipt"]:
        return None
    store = clean(data.get("store"))
    read = ReadReceipt(
        store=store,
        read_store=store,
        purchased_on=_date(data.get("date")),
        purchased_time=_time(data.get("time")),
        total=_yen(data.get("total")),
        tax=abs(_yen(data.get("tax_added")) or 0),
        discount=abs(_yen(data.get("discount")) or 0),
        payments=tuple(
            (clean(p.get("method")) or "不明", _required_yen(p.get("amount")))
            for p in _list(data, "payments", MAX_PAYMENTS)
        ),
        items=tuple(_item(n, row) for n, row in enumerate(_list(data, "items", MAX_ITEMS), start=1)),
        is_cut_off=data.get("is_cut_off") is not False,
    )
    return with_whole_item(_with_printed_tax(read, abs(_yen(data.get("tax_printed")) or 0)))


def problems(read: ReadReceipt, today: date) -> tuple[str, ...]:
    """内訳に使ってよいかを、プログラムで確かめる。空なら使える。"""
    found = []
    if read.is_cut_off:
        found.append(CUT_OFF)
    if not read.store:
        found.append("店の名前が読めません")
    if read.purchased_on is None:
        found.append("日付が読めません")
    elif not today - MAX_AGE <= read.purchased_on <= today:
        found.append(f"日付 ({read.purchased_on:%Y/%-m/%-d}) が正しくないようです")
    if read.total is None:
        found.append("合計が読めません")
        return tuple(found)
    if not read.items:
        found.append("品目が読めません")
    elif read.items_total != read.total:
        found.append(f"品目の合計 {read.items_total:,}円 が、レシートの合計 {read.total:,}円 と合いません")
    if needs_label(read):
        found.append(NO_ITEMS)
    paid = sum(amount for _, amount in read.payments)
    if read.payments and paid != read.total:
        found.append(f"支払いの合計 {paid:,}円 が、レシートの合計 {read.total:,}円 と合いません")
    return tuple(found)
