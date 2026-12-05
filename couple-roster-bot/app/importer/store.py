"""取り込みの下書きの保存・読み出し・確定・期限切れ (PROPOSAL-0021 §4.4)。

確定は 1 つのトランザクションで行う。途中で 1 行でも失敗したら (version の不一致など) 何も変えない。
確定・期限切れのあとは、行の中身 (個人情報) を消す。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.db.tables import import_rows, imports
from app.domain import EntryInput
from app.importer.plan import Action, Kind, PlannedRow, summarize
from app.repositories import entries as repo

TTL = timedelta(hours=24)


class ImportNotFound(LookupError):
    pass


class ImportClosed(RuntimeError):
    """確定済み・期限切れの下書き。"""

    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class InvalidDecision(ValueError):
    """選べない扱い・選んでいない行がある。message は利用者に見せる。"""


class StaleImport(RuntimeError):
    """下書きを作った後に名簿が変わった (version の不一致・相手の削除)。"""


@dataclass(frozen=True)
class ImportHeader:
    id: int
    source: str
    status: str
    created_by: str
    created_at: datetime
    summary: dict[str, int]


@dataclass(frozen=True)
class StoredRow:
    id: int
    row_number: int
    kind: Kind
    data: dict[str, Any] | None
    raw: dict[str, str] | None
    entry_id: int | None
    version: int | None
    matches: list[dict[str, Any]]
    default_action: Action | None
    message: str | None

    def planned(self) -> PlannedRow:
        return PlannedRow(
            row_number=self.row_number, kind=self.kind, data=self.data, raw=self.raw or {},
            entry_id=self.entry_id, version=self.version, matches=tuple(self.matches),
            default_action=self.default_action, message=self.message,
        )


@dataclass(frozen=True)
class ApplyResult:
    created: int
    updated: int
    skipped: int


def save(conn: Connection, source: str, by: str, now: datetime, planned: Sequence[PlannedRow]) -> int:
    import_id = conn.execute(
        imports.insert()
        .values(source=source, status="preview", created_by=by, created_at=now, summary=summarize(planned))
        .returning(imports.c.id)
    ).scalar_one()
    if planned:
        conn.execute(
            import_rows.insert(),
            [
                {
                    "import_id": import_id,
                    "row_number": p.row_number,
                    "kind": p.kind.value,
                    "data": p.data,
                    "raw": p.raw,
                    "entry_id": p.entry_id,
                    "version": p.version,
                    "matches": list(p.matches),
                    "default_action": p.default_action.value if p.default_action else None,
                    "message": p.message,
                }
                for p in planned
            ],
        )
    return import_id


def _as_aware(value: datetime, now: datetime) -> datetime:
    # SQLite は timezone を落として返すので、比べる相手に合わせる
    return value.replace(tzinfo=now.tzinfo) if value.tzinfo is None and now.tzinfo else value


def header(conn: Connection, import_id: int, now: datetime) -> ImportHeader:
    row = conn.execute(sa.select(imports).where(imports.c.id == import_id)).mappings().first()
    if row is None:
        raise ImportNotFound(import_id)
    status = row["status"]
    if status == "preview" and _as_aware(row["created_at"], now) + TTL < now:
        status = "expired"
    return ImportHeader(
        id=row["id"], source=row["source"], status=status, created_by=row["created_by"],
        created_at=row["created_at"], summary=row["summary"] or {},
    )


def rows(conn: Connection, import_id: int) -> list[StoredRow]:
    result = conn.execute(
        sa.select(import_rows).where(import_rows.c.import_id == import_id).order_by(import_rows.c.row_number)
    ).mappings()
    return [
        StoredRow(
            id=r["id"], row_number=r["row_number"], kind=Kind(r["kind"]), data=r["data"], raw=r["raw"],
            entry_id=r["entry_id"], version=r["version"], matches=r["matches"] or [],
            default_action=Action(r["default_action"]) if r["default_action"] else None, message=r["message"],
        )
        for r in result
    ]


def _resolve(stored: Sequence[StoredRow], decisions: Mapping[int, str]) -> dict[int, Action]:
    """行 id → 扱い。選ばれていなければ既定。選べない扱い・既定の無い行が未選択なら InvalidDecision。"""
    resolved: dict[int, Action] = {}
    missing = []
    for r in stored:
        raw = decisions.get(r.id)
        if raw is None:
            if r.default_action is None:
                missing.append(r.row_number)
                continue
            resolved[r.id] = r.default_action
            continue
        try:
            action = Action(raw)
        except ValueError as e:
            raise InvalidDecision(f"{r.row_number} 行目: 扱いの値が正しくありません") from e
        if action not in r.planned().choices():
            raise InvalidDecision(f"{r.row_number} 行目: その扱いは選べません")
        resolved[r.id] = action
    if missing:
        head = "・".join(f"{n}行目" for n in missing[:5])
        raise InvalidDecision(f"扱いを選んでいない行があります: {head}")
    return resolved


def _apply_row(conn: Connection, r: StoredRow, action: Action, by: str, now: datetime) -> None:
    assert r.data is not None
    inp = EntryInput(**r.data)
    if action == Action.CREATE:
        repo.create(conn, inp, by, now, action="import")
        return
    assert r.entry_id is not None
    version = r.version
    if version is None:  # 古い下書きなど。今の version で上書きしない
        raise StaleImport(r.row_number)
    try:
        repo.update(conn, r.entry_id, inp, by, now, expected_version=version, action="import")
    except (repo.VersionConflict, repo.EntryNotFound) as e:
        raise StaleImport(r.row_number) from e


def apply(
    conn: Connection, import_id: int, decisions: Mapping[int, str], by: str, now: datetime
) -> ApplyResult:
    """呼び出し側のトランザクションの中で確定する (例外なら呼び出し側で丸ごと戻る)。"""
    head = header(conn, import_id, now)
    if head.status != "preview":
        raise ImportClosed(head.status)
    stored = rows(conn, import_id)
    resolved = _resolve(stored, decisions)
    counts = {Action.CREATE: 0, Action.UPDATE: 0, Action.SKIP: 0}
    for r in stored:
        action = resolved[r.id]
        if action != Action.SKIP:
            _apply_row(conn, r, action, by, now)
        counts[action] += 1
    result = ApplyResult(created=counts[Action.CREATE], updated=counts[Action.UPDATE], skipped=counts[Action.SKIP])
    conn.execute(
        imports.update()
        .where(imports.c.id == import_id)
        .values(status="applied", applied_by=by, applied_at=now)
    )
    _forget(conn, [import_id])
    return result


def _forget(conn: Connection, ids: Sequence[int]) -> None:
    conn.execute(
        # JSON 列に None を入れると JSON の null になるので、SQL の NULL を明示する
        import_rows.update()
        .where(import_rows.c.import_id.in_(ids))
        .values(data=sa.null(), raw=sa.null(), matches=sa.null())
    )


def expire_old(conn: Connection, now: datetime) -> int:
    """24 時間を過ぎた下書きを期限切れにし、行の中身を消す。件数を返す。"""
    ids = [r[0] for r in conn.execute(
        sa.select(imports.c.id).where(imports.c.status == "preview", imports.c.created_at < now - TTL)
    )]
    if ids:
        conn.execute(imports.update().where(imports.c.id.in_(ids)).values(status="expired"))
        _forget(conn, ids)
    return len(ids)
