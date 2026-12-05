"""取り込む表 (スプレッドシート・CSV) の読み取り。1 行目の見出しで列を決める (PROPOSAL-0021 §4.4)。

年賀状ソフトなどから貼り付けた表でも使えるよう、よくある見出しの別名を受け付ける。
"""
from __future__ import annotations

import csv
import io
import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.domain import nfkc

# 名簿の項目 → 受け付ける見出し (NFKC・空白と括弧を除いて小文字にしてから比べる)
HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("名前", "氏名", "宛名", "お名前", "姓名", "name"),
    "kana": ("ふりがな", "フリガナ", "よみ", "ヨミ", "読み", "よみがな", "ヨミガナ", "かな", "カナ", "氏名カナ", "kana"),
    "postal_code": ("郵便番号", "〒", "郵便", "郵便番号1", "zip", "zipcode", "postalcode"),
    "address1": ("住所", "住所1", "住所(番地まで)", "住所番地まで", "address", "address1"),
    "address2": ("建物名", "住所2", "建物", "マンション名", "建物名・部屋番号", "address2"),
    "relation": ("間柄", "続柄", "関係", "分類", "グループ", "relation"),
    "side": ("側", "どちらの側", "side"),
    "note": ("メモ", "備考", "連名", "note", "memo"),
    "id": ("id",),
    "version": ("version",),
}
FIELDS = ("name", "kana", "postal_code", "address1", "address2", "relation", "side", "note")

_STRIP_RE = re.compile(r"[\s()（）「」\[\]]")


class TableError(ValueError):
    """表として読めない (見出しが足りない・行が多すぎる・文字コードが分からない)。"""


def _header_key(value: str) -> str:
    return _STRIP_RE.sub("", nfkc(value)).lower()


_ALIAS_TO_FIELD = {_header_key(a): f for f, aliases in HEADER_ALIASES.items() for a in aliases}


@dataclass(frozen=True)
class SourceRow:
    row_number: int  # 表の行番号 (1 始まり。見出しが 1 行目)
    values: dict[str, str]  # 名簿の項目 → 値 (空なら入らない)
    id: int | None = None
    version: int | None = None
    bad_id: str | None = None  # id 列に数字以外が入っていた


def map_header(header: Sequence[str]) -> dict[int, str]:
    """列番号 → 名簿の項目。同じ項目の列が 2 つあれば左を使う。"""
    mapping: dict[int, str] = {}
    for i, h in enumerate(header):
        field = _ALIAS_TO_FIELD.get(_header_key(str(h)))
        if field and field not in mapping.values():
            mapping[i] = field
    return mapping


def read_table(table: Sequence[Sequence[str]], *, max_rows: int) -> list[SourceRow]:
    if not table:
        return []
    mapping = map_header(table[0])
    found = set(mapping.values())
    if not {"name", "address1"} <= found:
        raise TableError("1 行目の見出しに「名前」（氏名）と「住所」が見つかりません")
    body = [(i + 2, r) for i, r in enumerate(table[1:]) if any(str(c).strip() for c in r)]
    if len(body) > max_rows:
        raise TableError(f"行が多すぎます（{len(body)} 行）。1 回に {max_rows} 行までにしてください")
    rows = []
    for number, cells in body:
        values: dict[str, str] = {}
        for idx, field in mapping.items():
            cell = str(cells[idx]).strip() if idx < len(cells) else ""
            if cell:
                values[field] = cell
        raw_id = values.pop("id", "")
        raw_version = values.pop("version", "")
        rows.append(
            SourceRow(
                row_number=number,
                values=values,
                id=int(raw_id) if raw_id.isdigit() else None,
                version=int(raw_version) if raw_version.isdigit() else None,
                bad_id=raw_id if raw_id and not raw_id.isdigit() else None,
            )
        )
    return rows


def decode_csv(data: bytes) -> list[list[str]]:
    """UTF-8 (BOM 付きも) か Shift_JIS (cp932) の CSV を読む。年賀状ソフトの書き出しは cp932 が多い。"""
    for encoding in ("utf-8-sig", "cp932"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise TableError("文字コードが分かりません（UTF-8 か Shift_JIS で保存してください）")
    return [row for row in csv.reader(io.StringIO(text))]
