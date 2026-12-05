"""写真の読み取りの下書き (ocr_drafts)。フォームが ?ocr=<id> で開いて、人が確かめてから保存する。

下書きは 24 時間で期限切れにし、読み取った名前・住所 (people) を消す。写真は保存しない。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.db.tables import ocr_drafts
from app.ocr.reader import Person

TTL = timedelta(hours=24)


class DraftNotFound(LookupError):
    pass


class DraftExpired(Exception):
    pass


@dataclass(frozen=True)
class Draft:
    id: int
    created_by: str
    created_at: datetime
    people: tuple[Person, ...]


def _as_aware(value: datetime, now: datetime) -> datetime:
    # SQLite は timezone を落として返すので、比べる相手に合わせる
    return value.replace(tzinfo=now.tzinfo) if value.tzinfo is None and now.tzinfo else value


def save(conn: Connection, people: Sequence[Person], by: str, now: datetime) -> int:
    res = conn.execute(
        ocr_drafts.insert().values(
            created_by=by, created_at=now, status="ready", people=[p.to_json() for p in people]
        )
    )
    return int(res.inserted_primary_key[0])


def get(conn: Connection, draft_id: int, now: datetime) -> Draft:
    row = conn.execute(sa.select(ocr_drafts).where(ocr_drafts.c.id == draft_id)).mappings().first()
    if row is None:
        raise DraftNotFound(draft_id)
    if row["status"] != "ready" or _as_aware(row["created_at"], now) + TTL < now or row["people"] is None:
        raise DraftExpired(draft_id)
    return Draft(
        id=row["id"],
        created_by=row["created_by"],
        created_at=_as_aware(row["created_at"], now),
        people=tuple(Person.from_json(p) for p in row["people"] if isinstance(p, dict)),
    )


def expire_old(conn: Connection, now: datetime) -> int:
    """24 時間を過ぎた下書きを期限切れにし、読み取った中身を消す。件数を返す。"""
    res = conn.execute(
        ocr_drafts.update()
        .where(ocr_drafts.c.status == "ready", ocr_drafts.c.created_at < now - TTL)
        .values(status="expired", people=sa.null())
    )
    return res.rowcount or 0
