"""取り込む行の分類 (DB に触れない純粋な関数。PROPOSAL-0021 §4.4)。

| 分類      | 条件 | 既定の扱い |
|-----------|------|-----------|
| new       | id が無い・重複に当たらない | create |
| update    | id があり、DB と違い、version が DB と同じ | update |
| unchanged | id があり、DB と同じ | skip (確認画面に出さない) |
| conflict  | id があり、DB と違い、version が DB より古い (書き出しの後に LINE で変わった) | skip (DB を優先) |
| duplicate | id が無く、「同じ人」「同じ人かも」に当たる (DB または同じ表の上の行) | 同じ人 → skip / かも → 人が選ぶ |
| error     | 必須の欠け・形の誤り・id が DB に無い | skip |
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

from app import dedupe
from app.commands import RELATION_ALIASES
from app.domain import RELATIONS, EntryInput, ValidationError, nfkc
from app.importer.reader import FIELDS, SourceRow
from app.repositories.entries import Candidate, Entry


class Kind(StrEnum):
    NEW = "new"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    CONFLICT = "conflict"
    DUPLICATE = "duplicate"
    ERROR = "error"


class Action(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    SKIP = "skip"


# 分類ごとに選べる扱い
CHOICES: dict[Kind, tuple[Action, ...]] = {
    Kind.NEW: (Action.CREATE, Action.SKIP),
    Kind.UPDATE: (Action.UPDATE, Action.SKIP),
    Kind.UNCHANGED: (Action.SKIP,),
    Kind.CONFLICT: (Action.SKIP,),
    Kind.DUPLICATE: (Action.CREATE, Action.UPDATE, Action.SKIP),
    Kind.ERROR: (Action.SKIP,),
}

UNKNOWN_RELATION_NOTE = "間柄が空か選択肢に無いので「その他」にしました"


@dataclass(frozen=True)
class PlannedRow:
    row_number: int
    kind: Kind
    data: dict[str, Any] | None = None
    raw: dict[str, str] = field(default_factory=dict)
    entry_id: int | None = None
    version: int | None = None
    matches: tuple[dict[str, Any], ...] = ()
    default_action: Action | None = Action.SKIP
    message: str | None = None

    def choices(self) -> tuple[Action, ...]:
        choices = CHOICES[self.kind]
        # 同じ表の中の行とだけ重なるときは、更新する相手 (DB の人) がいない
        if self.kind == Kind.DUPLICATE and self.entry_id is None:
            return tuple(c for c in choices if c != Action.UPDATE)
        return choices


def _validate(values: Mapping[str, str]) -> tuple[EntryInput, str | None]:
    note = None
    raw_relation = nfkc(values.get("relation", ""))
    relation = RELATION_ALIASES.get(raw_relation, raw_relation)
    if relation not in RELATIONS:
        relation, note = "その他", UNKNOWN_RELATION_NOTE
    inp = EntryInput.validate(**{f: values.get(f) for f in FIELDS if f != "relation"}, relation=relation)
    return inp, note


def _same(inp: EntryInput, entry: Entry) -> bool:
    return all(getattr(entry, k) == v for k, v in asdict(inp).items())


def _person(inp: EntryInput, ident: int | None = None) -> dedupe.Person:
    return dedupe.Person(name=inp.name, address1=inp.address1, kana=inp.kana, postal_code=inp.postal_code, id=ident)


def _match_json(c: Candidate, level: dedupe.Level, reasons: tuple[str, ...]) -> dict[str, Any]:
    return {
        "entry_id": c.id,
        "name": c.name,
        "postal_code": c.postal_code,
        "address1": c.address1,
        "relation": c.relation,
        "level": level.value,
        "label": dedupe.LEVEL_LABEL[level],
        "reasons": list(reasons),
    }


def _plan_with_id(src: SourceRow, inp: EntryInput, note: str | None, entry: Entry | None) -> PlannedRow:
    data, raw = asdict(inp), src.values
    if entry is None:
        return PlannedRow(src.row_number, Kind.ERROR, raw=raw, message=f"id {src.id} の人が見つかりません（削除済みかも）")
    if _same(inp, entry):
        return PlannedRow(src.row_number, Kind.UNCHANGED, data=data, raw=raw, entry_id=entry.id)
    if src.version is not None and src.version == entry.version:
        return PlannedRow(
            src.row_number, Kind.UPDATE, data=data, raw=raw, entry_id=entry.id, version=entry.version,
            default_action=Action.UPDATE, message=note,
        )
    return PlannedRow(
        src.row_number, Kind.CONFLICT, data=data, raw=raw, entry_id=entry.id,
        message="書き出しの後に LINE で変更されています。名簿の内容を優先します",
    )


def plan_rows(
    rows: Sequence[SourceRow],
    entries: Mapping[int, Entry],
    candidates: Sequence[Candidate],
) -> list[PlannedRow]:
    """entries は削除されていない全員、candidates は重複の判定の相手 (削除済みを含む)。"""
    by_id = {c.id: c for c in candidates if not c.deleted}
    people = [dedupe.Person(name=c.name, address1=c.address1, kana=c.kana, postal_code=c.postal_code, id=c.id)
              for c in by_id.values()]
    accepted: list[tuple[int, dedupe.Person]] = []  # この表の上の行で、新しく入る予定の人
    planned: list[PlannedRow] = []
    for src in rows:
        if src.bad_id:
            planned.append(PlannedRow(src.row_number, Kind.ERROR, raw=src.values, message="id 列が数字ではありません"))
            continue
        try:
            inp, note = _validate(src.values)
        except ValidationError as e:
            planned.append(PlannedRow(src.row_number, Kind.ERROR, raw=src.values, message=str(e)))
            continue
        if src.id is not None:
            planned.append(_plan_with_id(src, inp, note, entries.get(src.id)))
            continue
        planned.append(_plan_new(src, inp, note, people, by_id, entries, accepted))
    return planned


def _plan_new(
    src: SourceRow,
    inp: EntryInput,
    note: str | None,
    people: list[dedupe.Person],
    by_id: Mapping[int, Candidate],
    entries: Mapping[int, Entry],
    accepted: list[tuple[int, dedupe.Person]],
) -> PlannedRow:
    data, raw, target = asdict(inp), src.values, _person(inp)
    strong = {dedupe.Level.EXACT, dedupe.Level.SUSPECT}
    db_hits = [m for m in dedupe.find_matches(target, people) if m.verdict.level in strong]
    if db_hits:
        top = db_hits[0]
        exact = top.verdict.level == dedupe.Level.EXACT
        return PlannedRow(
            src.row_number, Kind.DUPLICATE, data=data, raw=raw,
            entry_id=top.other.id, version=entries[top.other.id].version if top.other.id in entries else None,
            matches=tuple(_match_json(by_id[m.other.id], m.verdict.level, m.verdict.reasons) for m in db_hits[:3]),  # type: ignore[index]
            default_action=Action.SKIP if exact else None, message=note,
        )
    for number, other in accepted:
        verdict = dedupe.compare(target, other)
        if verdict is not None and verdict.level in strong:
            exact = verdict.level == dedupe.Level.EXACT
            label = dedupe.LEVEL_LABEL[verdict.level]
            return PlannedRow(
                src.row_number, Kind.DUPLICATE, data=data, raw=raw,
                default_action=Action.SKIP if exact else None,
                message=f"この表の {number} 行目と{label}（{'・'.join(verdict.reasons)}）",
            )
    accepted.append((src.row_number, target))
    return PlannedRow(src.row_number, Kind.NEW, data=data, raw=raw, default_action=Action.CREATE, message=note)


def summarize(planned: Sequence[PlannedRow]) -> dict[str, int]:
    counts = {k.value: 0 for k in Kind}
    for p in planned:
        counts[p.kind.value] += 1
    counts["needs_choice"] = sum(1 for p in planned if p.default_action is None)
    return counts
