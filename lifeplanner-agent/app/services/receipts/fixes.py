"""LINE で送られた直し (「3 258円」「3 お酒」「合計 1,200円」など) を読み取り、レシートの中身に当てる。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from services.receipts.categories import CATEGORIES, DETAIL_HOMES, DETAILS
from services.receipts.parse import MAX_ITEMS, MAX_YEN, ReadItem, ReadReceipt, clean

MAX_LINES = 50
MAX_DIGITS = 15  # 長すぎる数字は int にできない

HOW_TO_FIX = (
    "直したい品の番号と、正しい内容を送ってください (何行でもまとめて送れます)。\n"
    "3 258円 (値引き前の金額)\n"
    "3 名前 たまご 10個\n"
    "3 お酒 (分類)\n"
    "3 値引き 30円\n"
    "3 数量 2\n"
    "3 消す\n"
    "追加 牛乳 258円\n"
    "店名・日付・合計・支払い・外税・値引きは「合計 1,200円」のように送ってください。"
)

_NUMBERED = re.compile(r"(\d{1,3})(?:番目?\s*(?:は|を|の)?\s*|[.:、)]?\s+)(.+)")
_YEN = re.compile(r"[¥\\]?\s*(-?\d[\d,]*)\s*円?")
_ADD = re.compile(r"追加\s+(.+?)\s+([¥\\]?-?\d[\d,]*\s*円?)")
_DATE = re.compile(r"(?:(\d{4})[/年-])?(\d{1,2})[/月-](\d{1,2})日?")
# 「12 月の食費」「3 ヶ月前」のような、番号ではない数字に続く文字
_PERIOD = re.compile(r"[かヶヵカケ箇]?月|年|日|週")
_QUANTITY = re.compile(r"(\d{1,3})\s*(?:個|点|本|枚|袋|つ)?")
_YEN_WORDS = {"合計": "total", "外税": "tax", "税": "tax", "値引き": "whole_discount", "割引": "whole_discount"}


class FixError(ValueError):
    """直しとして送られたが、読めない・当てられない。文はそのまま LINE に返す。"""


@dataclass(frozen=True)
class Fix:
    kind: str
    position: int | None  # 品目の番号。レシート全体のことなら None
    value: Any


def _labels() -> dict[str, tuple[str | None, str | None, str]]:
    """分類の言葉 → (大項目, 中項目, 細目)。先に入れたものを優先する。None は今のまま。"""
    found: dict[str, tuple[str | None, str | None, str]] = {d: (None, None, d) for d in DETAILS}
    for category, subcategories in CATEGORIES.items():
        for subcategory in subcategories:
            found.setdefault(subcategory, (category, subcategory, ""))
    for category in CATEGORIES:
        found.setdefault(category, (category, "", ""))
    for word, label in list(found.items()):
        for part in word.split("・"):
            found.setdefault(part, label)
            found.setdefault(part.removeprefix("お"), label)
    return found


_LABELS = _labels()


def _yen(text: str) -> int | None:
    found = _YEN.fullmatch(text)
    if not found:
        return None
    digits = found[1].replace(",", "")
    if len(digits) > MAX_DIGITS or abs(yen := int(digits)) > MAX_YEN:
        raise FixError(f"金額が大きすぎます: {text[:20]}")
    return yen


def _unclear(line: str) -> FixError:
    return FixError(f"「{line[:30]}」を読み取れませんでした。何も変えていません。")


def _parse_item(line: str, position: int, body: str) -> Fix | None:
    if body in ("消す", "消して", "削除"):
        return Fix("remove", position, None)
    word, _, rest = body.partition(" ")
    if word in ("名前", "品名") and clean(rest):
        return Fix("name", position, clean(rest))
    if word in ("値引き", "割引") and (yen := _yen(rest)) is not None:
        return Fix("discount", position, abs(yen))
    if word == "数量" and (found := _QUANTITY.fullmatch(rest)) and int(found[1]) > 0:
        return Fix("quantity", position, int(found[1]))
    if word == "金額":
        body = rest
    if (yen := _yen(body)) is not None:
        return Fix("amount", position, yen)
    label = _LABELS.get(rest if word == "分類" else body)
    if label is None:
        if _PERIOD.match(body):
            return None
        raise _unclear(line)
    return Fix("label", position, label)


def _parse_date(line: str, text: str, today: date) -> Fix:
    found = _DATE.fullmatch(text)
    if not found:
        raise _unclear(line)
    year, month, day = (int(n) if n else None for n in found.groups())
    try:
        value = date(year or today.year, month, day)
        if year is None and value > today:  # 年が無ければ、いちばん近い過去の日
            value = date(today.year - 1, month, day)
    except ValueError:
        raise _unclear(line) from None
    return Fix("date", None, value)


def _parse_line(line: str, today: date) -> Fix | None:
    """直しに見えなければ None。"""
    if line.endswith("?"):
        return None
    if found := _NUMBERED.fullmatch(line):
        return _parse_item(line, int(found[1]), found[2])
    word, _, rest = line.partition(" ")
    if word == "追加" and rest:
        found = _ADD.fullmatch(line)
        name = clean(found[1]) if found else ""
        if not name:
            raise _unclear(line)
        return Fix("add", None, (name, _yen(found[2])))
    if word in ("店名", "店") and clean(rest):
        return Fix("store", None, clean(rest))
    if word in ("支払い", "支払") and clean(rest):
        return Fix("payment", None, clean(rest))
    if word == "日付" and rest[:1].isdigit():
        return _parse_date(line, rest, today)
    if word in _YEN_WORDS and (yen := _yen(rest)) is not None:
        kind = _YEN_WORDS[word]
        return Fix(kind, None, yen if kind == "total" else abs(yen))
    return None


def parse_fixes(text: str, today: date) -> tuple[Fix, ...] | None:
    """直しでない文 (質問など) なら None。1 行でも読めなければ FixError で、全部やめる。"""
    normal = [" ".join(unicodedata.normalize("NFKC", raw).split()) for raw in text.splitlines()]
    lines = [line for line in normal if line]
    if len(lines) > MAX_LINES:
        return None
    fixes = [_parse_line(line, today) for line in lines]
    if not any(fixes):
        return None
    for line, fix in zip(lines, fixes, strict=True):
        if fix is None:
            raise _unclear(line)
    return tuple(f for f in fixes if f)


def _relabel(item: ReadItem, label: tuple[str | None, str | None, str]) -> ReadItem:
    category, subcategory, detail = label
    if category is None:
        # 細目だけを言われたとき、今の大項目と合わなければ、細目に合うほうへ移す
        home = DETAIL_HOMES.get(detail)
        category, subcategory = (
            home if home and home[0] != item.category else (item.category, item.subcategory)
        )
    return replace(item, category=category, subcategory=subcategory, detail=detail)


_ITEM_CHANGES: dict[str, Callable[[ReadItem, Any], ReadItem]] = {
    "amount": lambda item, value: replace(item, amount=value),
    "discount": lambda item, value: replace(item, discount=value),
    "quantity": lambda item, value: replace(item, quantity=value),
    "name": lambda item, value: replace(item, name=value),
    "label": _relabel,
}
_WHOLE_CHANGES = {"store": "store", "date": "purchased_on", "tax": "tax", "whole_discount": "discount"}


def _change_item(read: ReadReceipt, fix: Fix) -> ReadReceipt:
    if all(i.position != fix.position for i in read.items):
        raise FixError(f"{fix.position} 番の品はありません。何も変えていません。")
    if fix.kind == "remove":
        return replace(read, items=tuple(i for i in read.items if i.position != fix.position))
    change = _ITEM_CHANGES[fix.kind]
    return replace(read, items=tuple(change(i, fix.value) if i.position == fix.position else i for i in read.items))


def _change_payment(read: ReadReceipt, method: str) -> ReadReceipt:
    if len(read.payments) > 1:
        raise FixError("支払い方法が 2 つ以上あるレシートは、支払いを直せません。何も変えていません。")
    amount = read.payments[0][1] if read.payments else read.total
    return replace(read, payments=((method, amount or 0),))


def apply_fixes(read: ReadReceipt, fixes: tuple[Fix, ...], last_position: int) -> ReadReceipt:
    """last_position はこれまでに使った番号の最大。消した品の番号を、足した品に使わない。"""
    for fix in fixes:
        if fix.position is not None:
            read = _change_item(read, fix)
        elif fix.kind == "add":
            if len(read.items) >= MAX_ITEMS:
                raise FixError("品目が多すぎます。何も変えていません。")
            last_position += 1
            name, amount = fix.value
            read = replace(read, items=(*read.items, ReadItem(name=name, amount=amount, position=last_position)))
        elif fix.kind == "payment":
            read = _change_payment(read, fix.value)
        elif fix.kind == "total":
            # 支払い方法が 1 つなら、払った額は合計と同じ
            payments = ((read.payments[0][0], fix.value),) if len(read.payments) == 1 else read.payments
            read = replace(read, total=fix.value, payments=payments)
        else:
            read = replace(read, **{_WHOLE_CHANGES[fix.kind]: fix.value})
    if len(read.payments) == 1 and read.total is not None and any(f.kind == "payment" for f in fixes):
        read = replace(read, payments=((read.payments[0][0], read.total),))
    return read
