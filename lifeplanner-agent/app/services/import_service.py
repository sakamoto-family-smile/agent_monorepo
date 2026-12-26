"""ME の CSV の取り込み (PROPOSAL-0022 §4.4.1)。LINE・inbox・API のどれもここを通る。

ME の画面と合計を合わせるため、振替や計算対象外も含む全行を保存し、CSV の期間の中で
「DB にあるのに CSV に無い」行は ME から消えたとみなして取り消す (物理削除はしない)。
途中で切れた CSV などで大量に消えないよう、取り消しが多すぎるときは保留して確定を待つ。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from agents.csv_importer import parse_bytes
from models.db import ImportBatch, Transaction
from models.transaction import ImportResult
from repositories.household import ensure_household
from repositories.import_batch import APPLIED, DISCARDED, HELD, list_by_status
from repositories.transaction import UpsertResult, active_in_period, upsert_transactions
from services import import_archive
from sqlalchemy.ext.asyncio import AsyncSession

MAX_CSV_BYTES = 5 * 1024 * 1024
# 取り消しがこの件数と割合の両方を超えた月があれば保留する
HOLD_MIN_REMOVALS = 5
HOLD_REMOVAL_RATIO = 0.2

DUPLICATE = "duplicate"

_PERIOD_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})")
# アプリ版は 1 年分で、名前に年しか入らない
_YEAR_PATTERN = re.compile(r"収入・支出詳細_(\d{4})(?![\d_-])")

# 取り込みは LINE・inbox・API から同時に来うる。突き合わせの途中で DB が変わらないよう 1 つずつ行う
_lock = asyncio.Lock()


@dataclass(frozen=True)
class Period:
    start: date
    end: date


@dataclass(frozen=True)
class ImportOutcome:
    """取り込みの結果。held のとき removed は「反映すると取り消す件数」。"""

    status: str
    parsed: ImportResult
    period: Period | None
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0


@dataclass(frozen=True)
class _Source:
    parsed: ImportResult
    period: Period | None
    sha256: str


def period_from_name(file_name: str) -> Period | None:
    """ME が付けた名前から期間を読む。

    Web 版は `収入・支出詳細_2026-04-01_2026-04-30.csv`、アプリ版は `収入・支出詳細_2026.csv`。
    """
    match = _PERIOD_PATTERN.search(file_name)
    year = _YEAR_PATTERN.search(file_name)
    if match is not None:
        first, last = match.groups()
    elif year is not None:
        first, last = f"{year[1]}-01-01", f"{year[1]}-12-31"
    else:
        return None
    try:
        start, end = date.fromisoformat(first), date.fromisoformat(last)
    except ValueError:
        return None
    return Period(start, end) if start <= end else None


def _checked_period(period: Period | None, parsed: ImportResult) -> Period | None:
    """中の日付が期間からはみ出すなら、ファイル名を信用しない。"""
    if period is None:
        return None
    inside = all(period.start <= t.date <= period.end for t in parsed.transactions)
    return period if inside else None


def _parse(raw: bytes, file_name: str) -> ImportResult:
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("ファイルが大きすぎます (5MB まで)")
    return parse_bytes(
        raw, source_label=file_name, include_transfers=True, include_excluded=True
    )


def _batch_period(batch: ImportBatch) -> Period | None:
    if batch.period_from is None or batch.period_to is None:
        return None
    return Period(batch.period_from, batch.period_to)


def _overlaps(a: Period | None, b: Period | None) -> bool:
    """期間がわからないものは、重なっているとみなす。"""
    if a is None or b is None:
        return True
    return a.start <= b.end and b.start <= a.end


async def _is_duplicate(session: AsyncSession, household_id: str, source: _Source) -> bool:
    """重なる期間の最後の取り込みと同じ中身か。

    間に別の CSV を挟んだ場合は、ME の側で元に戻したとみて取り込み直す。
    """
    for batch in await list_by_status(session, household_id, APPLIED):
        if _overlaps(_batch_period(batch), source.period):
            return batch.file_sha256 == source.sha256
    return False


def _too_many(removed: list[Transaction], active: list[Transaction]) -> bool:
    """月ごとに見る。1 年分をまとめて数えると、数か月分が欠けた CSV を見逃すため。"""
    totals = Counter((row.date.year, row.date.month) for row in active)
    gone = Counter((row.date.year, row.date.month) for row in removed)
    return any(
        count > HOLD_MIN_REMOVALS and count > totals[month] * HOLD_REMOVAL_RATIO
        for month, count in gone.items()
    )


async def _find_removed(
    session: AsyncSession, household_id: str, source: _Source
) -> tuple[list[Transaction], bool]:
    """ME から消えた行と、その数が多すぎるか。

    期間がわからないときと、読めなかった行があるときは、消えたと言い切れないので空にする。
    """
    if source.period is None or source.parsed.skipped_invalid:
        return [], False
    active = await active_in_period(
        session, household_id, source.period.start, source.period.end
    )
    ids = {t.source_id for t in source.parsed.transactions}
    removed = [row for row in active if row.source_id not in ids]
    if not ids:  # 見出しだけの CSV は、件数が少なくても確かめる
        return removed, bool(removed)
    return removed, _too_many(removed, active)


async def _discard_held(
    session: AsyncSession, household_id: str, period: Period | None
) -> None:
    """同じ期間の新しい CSV が来たら、古い保留は確定できないようにする。"""
    for batch in await list_by_status(session, household_id, HELD):
        if _overlaps(_batch_period(batch), period):
            batch.status = DISCARDED


async def _apply(
    session: AsyncSession, batch: ImportBatch, source: _Source, removed: list[Transaction]
) -> UpsertResult:
    result = await upsert_transactions(
        session, batch.household_id, source.parsed.transactions, import_batch_id=batch.id
    )
    now = datetime.now(UTC)
    for row in removed:
        row.removed_at = now
        row.import_batch_id = batch.id
    batch.status = APPLIED
    batch.inserted_count = result.inserted
    batch.updated_count = result.updated
    batch.removed_count = len(removed)
    return result


async def _record(
    session: AsyncSession, household_id: str, source: _Source, archive_name: str
) -> ImportOutcome:
    """履歴を作り、反映するか保留する。"""
    await ensure_household(session, household_id)
    await _discard_held(session, household_id, source.period)
    removed, too_many = await _find_removed(session, household_id, source)
    batch = ImportBatch(
        household_id=household_id,
        status=HELD,
        file_sha256=source.sha256,
        archive_name=archive_name,
        period_from=source.period.start if source.period else None,
        period_to=source.period.end if source.period else None,
        row_count=source.parsed.total_rows,
        removed_count=len(removed),
    )
    session.add(batch)
    await session.flush()
    outcome = ImportOutcome(HELD, source.parsed, source.period, removed=len(removed))
    if too_many:
        return outcome
    return _applied(outcome, await _apply(session, batch, source, removed))


def _applied(outcome: ImportOutcome, result: UpsertResult) -> ImportOutcome:
    return replace(
        outcome,
        status=APPLIED,
        inserted=result.inserted,
        updated=result.updated,
        unchanged=result.unchanged,
    )


def _emit(outcome: ImportOutcome, household_id: str, source: str) -> None:
    from instrumentation import emit_business

    emit_business(
        domain="csv_import",
        action="csv_imported",
        resource_type="transaction_batch",
        resource_id=outcome.parsed.source_file,
        attributes={
            "source": source,
            "status": outcome.status,
            "total_rows": outcome.parsed.total_rows,
            "imported": outcome.parsed.imported,
            "skipped_invalid": outcome.parsed.skipped_invalid,
            "duplicates_in_file": outcome.parsed.duplicates_in_file,
            "inserted": outcome.inserted,
            "updated": outcome.updated,
            "unchanged": outcome.unchanged,
            "removed": outcome.removed,
        },
        user_id=household_id,
    )


async def import_csv(
    session: AsyncSession, household_id: str, raw: bytes, *, file_name: str, source: str
) -> ImportOutcome:
    """CSV を取り込んで commit する。CSV として読めなければ ValueError。"""
    parsed = _parse(raw, file_name)
    item = _Source(
        parsed=parsed,
        period=_checked_period(period_from_name(file_name), parsed),
        sha256=hashlib.sha256(raw).hexdigest(),
    )
    async with _lock:
        if await _is_duplicate(session, household_id, item):
            await _discard_held(session, household_id, item.period)
            await session.commit()
            outcome = ImportOutcome(DUPLICATE, parsed, item.period)
        else:
            archive_name = import_archive.save(raw, item.sha256)
            try:
                outcome = await _record(session, household_id, item, archive_name)
                await session.commit()
            except BaseException:
                await session.rollback()
                import_archive.discard(archive_name)
                raise
    _emit(outcome, household_id, source)
    return outcome


async def confirm_held(session: AsyncSession, household_id: str) -> ImportOutcome | None:
    """いちばん新しい保留を反映して commit する。保留が無ければ None。"""
    async with _lock:
        held = await list_by_status(session, household_id, HELD)
        if not held:
            return None
        batch = held[0]
        raw = import_archive.load(batch.archive_name, batch.file_sha256)
        item = _Source(
            parsed=_parse(raw, batch.archive_name),
            period=_batch_period(batch),
            sha256=batch.file_sha256,
        )
        removed, _ = await _find_removed(session, household_id, item)
        try:
            result = await _apply(session, batch, item, removed)
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    outcome = _applied(
        ImportOutcome(APPLIED, item.parsed, item.period, removed=len(removed)), result
    )
    _emit(outcome, household_id, "confirm")
    return outcome
