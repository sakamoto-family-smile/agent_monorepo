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


def create(conn: Connection, inp: EntryInput, by: str, now: datetime, *, action: str = "create") -> Entry:
    values = _snapshot(inp)
    entry_id = conn.execute(
        entries.insert()
        .values(**values, created_by=by, updated_by=by, created_at=now, updated_at=now, version=1)
        .returning(entries.c.id)
    ).scalar_one()
    conn.execute(
        entry_history.insert().values(
            entry_id=entry_id, action=action, before=None, after=values, changed_by=by, changed_at=now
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


# ── 更新・削除・復元 (PR2) ──────────────────────────────────────────────────


class EntryNotFound(LookupError):
    """指定の id の人がいない (削除済みを含む操作では、削除済みでない)。"""


class VersionConflict(RuntimeError):
    """フォームを開いた後に、もう一人が同じ人を変更・削除した。"""


@dataclass(frozen=True)
class Candidate:
    """重複の判定の比べる相手。削除済み (deleted_at あり) も含む。"""

    id: int
    name: str
    kana: str | None
    postal_code: str | None
    address1: str
    relation: str
    deleted: bool


def _values(inp: EntryInput) -> dict[str, str | None]:
    return _snapshot(inp)


def _current_values(conn: Connection, entry_id: int) -> tuple[dict[str, object], int, bool] | None:
    cols = [entries.c[k] for k in EntryInput.__dataclass_fields__]
    row = conn.execute(
        sa.select(*cols, entries.c.version, entries.c.deleted_at).where(entries.c.id == entry_id)
    ).first()
    if row is None:
        return None
    m = dict(row._mapping)
    version = m.pop("version")
    deleted = m.pop("deleted_at") is not None
    return m, version, deleted


def _history(conn: Connection, entry_id: int, action: str, before, after, by: str, now: datetime) -> None:
    conn.execute(
        entry_history.insert().values(
            entry_id=entry_id, action=action, before=before, after=after, changed_by=by, changed_at=now
        )
    )


def _guarded_update(
    conn: Connection, entry_id: int, expected_version: int, *, deleted: bool, values: dict[str, object]
) -> None:
    """version と削除の状態が想定どおりのときだけ書き換える。合わなければ例外。"""
    state = entries.c.deleted_at.is_not(None) if deleted else entries.c.deleted_at.is_(None)
    res = conn.execute(
        entries.update()
        .where(entries.c.id == entry_id, entries.c.version == expected_version, state)
        .values(**values, version=entries.c.version + 1)
    )
    if res.rowcount == 1:
        return
    current = _current_values(conn, entry_id)
    if current is None or current[2] != deleted:
        raise EntryNotFound(entry_id)
    raise VersionConflict(entry_id)


def update(
    conn: Connection,
    entry_id: int,
    inp: EntryInput,
    by: str,
    now: datetime,
    *,
    expected_version: int,
    action: str = "update",
) -> Entry:
    current = _current_values(conn, entry_id)
    if current is None or current[2]:
        raise EntryNotFound(entry_id)
    after = _values(inp)
    _guarded_update(
        conn, entry_id, expected_version, deleted=False, values={**after, "updated_by": by, "updated_at": now}
    )
    _history(conn, entry_id, action, current[0], after, by, now)
    entry = get(conn, entry_id)
    assert entry is not None
    return entry


def delete(conn: Connection, entry_id: int, by: str, now: datetime, *, expected_version: int) -> None:
    """論理削除。30 日は restore で戻せる (物理削除は PR3 の定期処理)。"""
    current = _current_values(conn, entry_id)
    if current is None or current[2]:
        raise EntryNotFound(entry_id)
    _guarded_update(
        conn, entry_id, expected_version, deleted=False, values={"deleted_at": now, "updated_by": by, "updated_at": now}
    )
    _history(conn, entry_id, "delete", current[0], None, by, now)


def restore(conn: Connection, entry_id: int, by: str, now: datetime) -> Entry:
    current = _current_values(conn, entry_id)
    if current is None or not current[2]:
        raise EntryNotFound(entry_id)
    _guarded_update(
        conn, entry_id, current[1], deleted=True, values={"deleted_at": None, "updated_by": by, "updated_at": now}
    )
    _history(conn, entry_id, "restore", None, current[0], by, now)
    entry = get(conn, entry_id)
    assert entry is not None
    return entry


def candidates(conn: Connection, *, include_deleted: bool) -> list[Candidate]:
    """重複の判定に使う全員 (数百〜千件なので全件読む)。"""
    query = sa.select(
        entries.c.id,
        entries.c.name,
        entries.c.kana,
        entries.c.postal_code,
        entries.c.address1,
        entries.c.relation,
        entries.c.deleted_at.is_not(None).label("deleted"),
    ).order_by(entries.c.id)
    if not include_deleted:
        query = query.where(entries.c.deleted_at.is_(None))
    return [Candidate(**r._mapping) for r in conn.execute(query)]


def get_many(conn: Connection, ids: list[int]) -> dict[int, Entry]:
    if not ids:
        return {}
    rows = conn.execute(sa.select(*_COLUMNS).where(entries.c.id.in_(ids), entries.c.deleted_at.is_(None)))
    return {r.id: _to_entry(r) for r in rows}


# ── 書き出し・掃除 (PR3) ────────────────────────────────────────────────────


def all_active(conn: Connection) -> list[Entry]:
    rows = conn.execute(sa.select(*_COLUMNS).where(entries.c.deleted_at.is_(None)).order_by(entries.c.id))
    return [_to_entry(r) for r in rows]


def purge_deleted(conn: Connection, before: datetime) -> int:
    """before より前に論理削除した人を消す (履歴も ON DELETE CASCADE で消える)。消した人数を返す。"""
    ids = [
        r[0]
        for r in conn.execute(
            sa.select(entries.c.id).where(entries.c.deleted_at.is_not(None), entries.c.deleted_at < before)
        )
    ]
    if not ids:
        return 0
    # SQLite は外部キーの ON DELETE を PRAGMA foreign_keys に頼るので、履歴は明示して消す
    conn.execute(entry_history.delete().where(entry_history.c.entry_id.in_(ids)))
    conn.execute(entries.delete().where(entries.c.id.in_(ids)))
    return len(ids)
