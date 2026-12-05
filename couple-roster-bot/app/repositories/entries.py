"""名簿 (entries) の読み書き。SQL はここにまとめる (PROPOSAL-0021 §4.6)。

- 削除は論理削除 (deleted_at)。検索・一覧には出さない
- 変更はすべて entry_history に残す
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.db.tables import entries, entry_history
from app.domain import EntryInput, nfkc, to_hiragana

# 検索語は空白区切りで 5 語まで (それ以上は無視する)
MAX_TERMS = 5
LIKE_ESCAPE = "\\"


@dataclass(frozen=True)
class Entry:
    id: int
    name: str
    kana: str | None
    postal_code: str | None
    address1: str
    address2: str | None
    relation: str
    side: str | None
    note: str | None
    created_by: str
    updated_by: str
    created_at: datetime
    updated_at: datetime
    version: int


@dataclass(frozen=True)
class Page:
    items: tuple[Entry, ...]
    total: int
    offset: int

    @property
    def next_offset(self) -> int | None:
        nxt = self.offset + len(self.items)
        return nxt if nxt < self.total else None


_COLUMNS = (
    entries.c.id,
    entries.c.name,
    entries.c.kana,
    entries.c.postal_code,
    entries.c.address1,
    entries.c.address2,
    entries.c.relation,
    entries.c.side,
    entries.c.note,
    entries.c.created_by,
    entries.c.updated_by,
    entries.c.created_at,
    entries.c.updated_at,
    entries.c.version,
)


def _to_entry(row: sa.Row) -> Entry:
    return Entry(**row._mapping)


def _snapshot(inp: EntryInput) -> dict[str, str | None]:
    return asdict(inp)


def _order_by() -> tuple[sa.ColumnElement, ...]:
    # ふりがな順。ふりがなの無い人は後ろに、名前順で並べる
    return (
        sa.case((entries.c.kana.is_(None), 1), else_=0),
        entries.c.kana,
        entries.c.name,
        entries.c.id,
    )


def _escape_like(term: str) -> str:
    return (
        term.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace("%", LIKE_ESCAPE + "%").replace("_", LIKE_ESCAPE + "_")
    )


def _term_clause(term: str) -> sa.ColumnElement[bool]:
    pattern = f"%{_escape_like(term)}%"
    kana_pattern = f"%{_escape_like(to_hiragana(term))}%"
    cols = (entries.c.name, entries.c.address1, entries.c.address2, entries.c.note, entries.c.postal_code)
    return sa.or_(
        *(c.ilike(pattern, escape=LIKE_ESCAPE) for c in cols),
        entries.c.kana.ilike(kana_pattern, escape=LIKE_ESCAPE),
    )


def search_terms(query: str) -> list[str]:
    return nfkc(query).split()[:MAX_TERMS]


def create(conn: Connection, inp: EntryInput, by: str, now: datetime) -> Entry:
    values = _snapshot(inp)
    entry_id = conn.execute(
        entries.insert()
        .values(**values, created_by=by, updated_by=by, created_at=now, updated_at=now, version=1)
        .returning(entries.c.id)
    ).scalar_one()
    conn.execute(
        entry_history.insert().values(
            entry_id=entry_id, action="create", before=None, after=values, changed_by=by, changed_at=now
        )
    )
    entry = get(conn, entry_id)
    assert entry is not None
    return entry


def get(conn: Connection, entry_id: int) -> Entry | None:
    row = conn.execute(
        sa.select(*_COLUMNS).where(entries.c.id == entry_id, entries.c.deleted_at.is_(None))
    ).first()
    return _to_entry(row) if row else None


def _page(conn: Connection, where: list[sa.ColumnElement[bool]], limit: int, offset: int) -> Page:
    cond = sa.and_(entries.c.deleted_at.is_(None), *where)
    total = conn.execute(sa.select(sa.func.count()).select_from(entries).where(cond)).scalar_one()
    rows = conn.execute(
        sa.select(*_COLUMNS).where(cond).order_by(*_order_by()).limit(limit).offset(offset)
    ).all()
    return Page(items=tuple(_to_entry(r) for r in rows), total=total, offset=offset)


def search(conn: Connection, query: str, *, limit: int, offset: int = 0) -> Page:
    """名前・ふりがな・郵便番号・住所・メモの部分一致。語が複数あればすべてを含む人。"""
    terms = search_terms(query)
    if not terms:
        return Page(items=(), total=0, offset=offset)
    return _page(conn, [_term_clause(t) for t in terms], limit, offset)


def list_entries(
    conn: Connection,
    *,
    relation: str | None = None,
    side: str | None = None,
    limit: int,
    offset: int = 0,
) -> Page:
    where: list[sa.ColumnElement[bool]] = []
    if relation:
        where.append(entries.c.relation == relation)
    if side:
        where.append(entries.c.side == side)
    return _page(conn, where, limit, offset)


def count_by_relation(conn: Connection) -> dict[str, int]:
    rows = conn.execute(
        sa.select(entries.c.relation, sa.func.count())
        .where(entries.c.deleted_at.is_(None))
        .group_by(entries.c.relation)
    ).all()
    return {r[0]: r[1] for r in rows}
