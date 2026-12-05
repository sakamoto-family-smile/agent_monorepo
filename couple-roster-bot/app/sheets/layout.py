"""「名簿」シートの列の並びと、シートの行 ⇄ 名簿の対応 (PROPOSAL-0021 §4.4)。

右端の `id` / `version` 列は取り込み (PR4) で「どの人の、どの版を直したか」を知るために使う。
書き出しは、シートに取り込んでいない変更 (id の無い行・id があって DB と違う行) があれば止める。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from app.domain import RELATIONS
from app.repositories.entries import Entry

# (見出し, Entry の属性)。編集できる列
FIELD_COLUMNS: tuple[tuple[str, str], ...] = (
    ("間柄", "relation"),
    ("側", "side"),
    ("名前", "name"),
    ("ふりがな", "kana"),
    ("郵便番号", "postal_code"),
    ("住所", "address1"),
    ("建物名", "address2"),
    ("メモ", "note"),
)
UPDATED_COLUMN = "更新日"
ID_COLUMN = "id"
VERSION_COLUMN = "version"
HEADER: tuple[str, ...] = (*(h for h, _ in FIELD_COLUMNS), UPDATED_COLUMN, ID_COLUMN, VERSION_COLUMN)
META_COLUMNS = (HEADER.index(ID_COLUMN), len(HEADER))

_RELATION_ORDER = {r: i for i, r in enumerate(RELATIONS)}


def sort_key(e: Entry) -> tuple[int, int, str, str, int]:
    """間柄の順 → ふりがな順 (無い人は後ろ) → 名前。"""
    return (_RELATION_ORDER.get(e.relation, len(RELATIONS)), e.kana is None, e.kana or "", e.name, e.id)


def entry_row(e: Entry, tz: ZoneInfo) -> list[str | int]:
    fields = [getattr(e, attr) or "" for _, attr in FIELD_COLUMNS]
    updated = e.updated_at.astimezone(tz) if e.updated_at.tzinfo else e.updated_at
    return [*fields, f"{updated:%Y-%m-%d}", e.id, e.version]


def build_rows(entries: Sequence[Entry], tz: ZoneInfo) -> list[list[str | int]]:
    return [list(HEADER), *(entry_row(e, tz) for e in sorted(entries, key=sort_key))]


@dataclass(frozen=True)
class Pending:
    """シートにあって、まだ DB に入っていない変更。"""

    new_rows: tuple[int, ...] = ()  # シートの行番号 (1 始まり。見出しが 1 行目)
    edited_rows: tuple[int, ...] = ()
    unknown_rows: tuple[int, ...] = ()  # 見出しが違う表 (貼り付けなど) の行

    @property
    def total(self) -> int:
        return len(self.new_rows) + len(self.edited_rows) + len(self.unknown_rows)


def _cell(row: Sequence[str], idx: int | None) -> str:
    if idx is None or idx >= len(row):
        return ""
    return str(row[idx]).strip()


def _as_int(value: str) -> int | None:
    return int(value) if value.isdigit() else None


def find_pending(sheet: Sequence[Sequence[str]], entries: Mapping[int, Entry]) -> Pending:
    """シートの中身と DB を比べる。entries は削除されていない全員 (id → Entry)。

    - id の無い行で、何か入っている → 新規 (取り込み待ち)
    - id があり、version が DB と同じで、編集できる列が DB と違う → 変更 (取り込み待ち)
    - version が DB より古い行は、書き出しの後に LINE で変わった人。DB を優先するので変更とみなさない
    - id が DB に無い (削除済みなど) 行は数えない
    """
    rows = [list(r) for r in sheet]
    data = [(i + 2, r) for i, r in enumerate(rows[1:]) if any(str(c).strip() for c in r)]
    if not data:
        return Pending()
    header = [str(c).strip() for c in rows[0]]
    if ID_COLUMN not in header or VERSION_COLUMN not in header:
        return Pending(unknown_rows=tuple(n for n, _ in data))
    col = {h: i for i, h in enumerate(header)}
    id_idx, ver_idx = col[ID_COLUMN], col[VERSION_COLUMN]
    new_rows: list[int] = []
    edited_rows: list[int] = []
    for number, row in data:
        raw_id = _cell(row, id_idx)
        if not raw_id:
            if any(_cell(row, col.get(h)) for h, _ in FIELD_COLUMNS):
                new_rows.append(number)
            continue
        entry = entries.get(_as_int(raw_id) or -1)
        if entry is None or _as_int(_cell(row, ver_idx)) != entry.version:
            continue
        if any(_cell(row, col.get(h)) != (getattr(entry, attr) or "") for h, attr in FIELD_COLUMNS):
            edited_rows.append(number)
    return Pending(new_rows=tuple(new_rows), edited_rows=tuple(edited_rows))


def describe(pending: Pending) -> str:
    parts = []
    if pending.new_rows:
        parts.append(f"新しい行 {len(pending.new_rows)}（{_rows(pending.new_rows)}）")
    if pending.edited_rows:
        parts.append(f"直した行 {len(pending.edited_rows)}（{_rows(pending.edited_rows)}）")
    if pending.unknown_rows:
        parts.append(f"見出しが名簿と違う表 {len(pending.unknown_rows)} 行")
    return "、".join(parts)


def _rows(numbers: Sequence[int], limit: int = 5) -> str:
    head = "・".join(f"{n}行目" for n in numbers[:limit])
    return head + (" ほか" if len(numbers) > limit else "")
