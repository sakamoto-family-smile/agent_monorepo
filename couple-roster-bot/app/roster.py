"""名簿の操作のうち、重複の判定と DB の読み書きをつなぐ部分。"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.engine import Connection

from app import dedupe
from app.domain import EntryInput
from app.repositories import entries as repo


@dataclass(frozen=True)
class DuplicateHit:
    candidate: repo.Candidate
    level: dedupe.Level
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class DuplicatePair:
    a: repo.Entry
    b: repo.Entry
    level: dedupe.Level
    reasons: tuple[str, ...]


def _person(c: repo.Candidate) -> dedupe.Person:
    return dedupe.Person(name=c.name, address1=c.address1, kana=c.kana, postal_code=c.postal_code, id=c.id)


def check_duplicates(conn: Connection, inp: EntryInput, *, exclude_id: int | None = None) -> list[DuplicateHit]:
    """入力と重なる人 (削除済みを含む)。判定の強い順。"""
    cands = repo.candidates(conn, include_deleted=True)
    by_id = {c.id: c for c in cands}
    target = dedupe.Person(
        name=inp.name, address1=inp.address1, kana=inp.kana, postal_code=inp.postal_code, id=exclude_id
    )
    return [
        DuplicateHit(candidate=by_id[m.other.id], level=m.verdict.level, reasons=m.verdict.reasons)
        for m in dedupe.find_matches(target, (_person(c) for c in cands))
        if m.other.id is not None
    ]


def blocking_hits(hits: list[DuplicateHit]) -> list[DuplicateHit]:
    """確認なしでは保存させない重なり (削除されていない人と「同じ人」)。"""
    return [h for h in hits if h.level == dedupe.Level.EXACT and not h.candidate.deleted]


def duplicate_pairs(conn: Connection, *, limit: int) -> tuple[list[DuplicatePair], int]:
    """今の名簿の重複の疑い (同じ人 / 同じ人かも)。(先頭 limit 組, 全体の組数)。"""
    cands = repo.candidates(conn, include_deleted=False)
    pairs = dedupe.find_pairs([_person(c) for c in cands])
    head = pairs[:limit]
    ids = sorted({p.a.id for p in head} | {p.b.id for p in head} - {None})  # type: ignore[arg-type]
    found = repo.get_many(conn, ids)  # type: ignore[arg-type]
    result = [
        DuplicatePair(a=found[p.a.id], b=found[p.b.id], level=p.verdict.level, reasons=p.verdict.reasons)  # type: ignore[index]
        for p in head
        if p.a.id in found and p.b.id in found
    ]
    return result, len(pairs)
