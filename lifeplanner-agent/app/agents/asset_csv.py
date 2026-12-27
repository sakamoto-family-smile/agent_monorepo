"""ME の「資産推移」の CSV の読み取り。

列は `日付, 合計（円）, 預金・現金（円）, 株式(現物)（円）, …`。種類の列は、持っている資産によって増減する。
"""

from __future__ import annotations

import csv
import io
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from utils.encoding import detect_encoding
from utils.money import to_yen

_DAY = "日付"
_TOTAL = "合計"
_UNIT = "(円)"
# これを外れるファイルは、壊れているか別のものとみなす
_MAX_DAYS = 4000
_MAX_TYPES = 30
_MAX_NAME_CHARS = 64  # asset_history.asset_type の長さ
_FIRST_DAY = date(2000, 1, 1)


@dataclass(frozen=True)
class AssetDay:
    day: date
    amounts: dict[str, int]  # 資産の種類 → 円


def _rows(raw: bytes) -> list[list[str]]:
    text = raw.decode(detect_encoding(raw), errors="replace")
    try:
        return [row for row in csv.reader(io.StringIO(text)) if any(cell.strip() for cell in row)]
    except csv.Error as e:
        raise ValueError("CSV として読めません") from e


def _names(header: list[str]) -> list[str]:
    return [unicodedata.normalize("NFKC", h).strip().removesuffix(_UNIT) for h in header]


def is_asset_csv(raw: bytes) -> bool:
    """見出しで見分ける (収入・支出詳細の CSV には「合計」の列が無い)。"""
    try:
        rows = _rows(raw.split(b"\n", 1)[0])
    except ValueError:
        return False
    return bool(rows) and _names(rows[0])[:2] == [_DAY, _TOTAL]


def _parse_row(names: list[str], row: list[str], line: int) -> AssetDay:
    if len(row) != len(names):
        raise ValueError(f"{line} 行目の列の数が見出しと合いません")
    if not row[1].strip():  # 0 円として取り込むと、資産がすべて消えた日に見える
        raise ValueError(f"{line} 行目の合計が空です")
    try:
        day = datetime.strptime(row[0].strip(), "%Y/%m/%d").date()
        total, *amounts = (int(to_yen(cell)) if cell.strip() else 0 for cell in row[1:])
    except ValueError as e:
        raise ValueError(f"{line} 行目の日付か金額を読めません") from e
    if not _FIRST_DAY <= day <= date.today() + timedelta(days=1):
        raise ValueError(f"{line} 行目の日付が範囲の外です")
    if total != sum(amounts):
        raise ValueError(f"{line} 行目の合計が内訳と合いません")
    return AssetDay(day, dict(zip(names[2:], amounts, strict=True)))


def parse_asset_csv(raw: bytes) -> list[AssetDay]:
    """古い順で返す。1 行でも読めなければ、途中で切れたファイルとみなして ValueError。"""
    header, *rows = _rows(raw)
    names = _names(header)
    types = names[2:]
    if (
        not 1 <= len(types) <= _MAX_TYPES
        or len(set(names)) != len(names)
        or not all(0 < len(t) <= _MAX_NAME_CHARS for t in types)
    ):
        raise ValueError("資産推移の CSV の列を読めません")
    if not rows:
        raise ValueError("資産推移の CSV に日付の行がありません")
    if len(rows) > _MAX_DAYS:
        raise ValueError("資産推移の CSV の行が多すぎます")
    days = [_parse_row(names, row, i) for i, row in enumerate(rows, start=2)]
    if len({d.day for d in days}) != len(days):
        raise ValueError("資産推移の CSV に同じ日付の行があります")
    return sorted(days, key=lambda d: d.day)
