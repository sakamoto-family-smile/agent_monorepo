"""期間のうち、CSV を取り込んだ日を調べる。データが無い期間を「0 円」と答えないために使う。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from models.db import Transaction
from repositories.import_batch import APPLIED, list_by_status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

JST = ZoneInfo("Asia/Tokyo")
_ONE_DAY = timedelta(days=1)

Status = Literal["complete", "partial", "none"]


@dataclass(frozen=True)
class Span:
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def __str__(self) -> str:
        return f"{self.start}〜{self.end}"


@dataclass(frozen=True)
class Coverage:
    status: Status
    missing: tuple[Span, ...]


@dataclass(frozen=True)
class ImportedDays:
    """取り込み済みの期間 (重なりなし・古い順) と、明細がある日。"""

    spans: tuple[Span, ...]
    first_day: date | None
    last_day: date | None  # データの最終日
    transaction_days: frozenset[date]

    def coverage(self, span: Span) -> Coverage:
        missing = _subtract(span, self.spans)
        if not missing:
            return Coverage("complete", ())
        is_empty = not any(s.start <= span.end and span.start <= s.end for s in self.spans)
        # 期間がわからない CSV から入った明細もあるので、明細があれば「無い」とは言わない
        if is_empty and not any(span.start <= d <= span.end for d in self.transaction_days):
            return Coverage("none", missing)
        return Coverage("partial", missing)


def _merge(spans: list[Span]) -> tuple[Span, ...]:
    merged: list[Span] = []
    for span in sorted(spans, key=lambda s: s.start):
        if merged and span.start <= merged[-1].end + _ONE_DAY:
            merged[-1] = Span(merged[-1].start, max(merged[-1].end, span.end))
        else:
            merged.append(span)
    return tuple(merged)


def _subtract(target: Span, covered: tuple[Span, ...]) -> tuple[Span, ...]:
    missing: list[Span] = []
    cursor = target.start
    for span in covered:
        if span.end < cursor or span.start > target.end:
            continue
        if span.start > cursor:
            missing.append(Span(cursor, span.start - _ONE_DAY))
        cursor = span.end + _ONE_DAY
    if cursor <= target.end:
        missing.append(Span(cursor, target.end))
    return tuple(missing)


async def load_imported_days(session: AsyncSession, household_id: str) -> ImportedDays:
    spans = []
    for batch in await list_by_status(session, household_id, APPLIED):
        if batch.period_from is None or batch.period_to is None:
            continue
        # 月の途中に落とした CSV の期間は月末までになっている。落とした日より先のデータは無い
        created = batch.created_at
        aware = created if created.tzinfo else created.replace(tzinfo=UTC)
        end = min(batch.period_to, aware.astimezone(JST).date())
        if batch.period_from <= end:
            spans.append(Span(batch.period_from, end))
    days = frozenset(
        await session.scalars(
            select(Transaction.date)
            .where(Transaction.household_id == household_id, Transaction.removed_at.is_(None))
            .distinct()
        )
    )
    merged = _merge(spans)
    return ImportedDays(
        spans=merged,
        first_day=min([*(s.start for s in merged), *days], default=None),
        last_day=max([*(s.end for s in merged), *days], default=None),
        transaction_days=days,
    )
