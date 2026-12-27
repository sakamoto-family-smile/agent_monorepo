"""ME の「資産推移」の CSV の取り込み。

収入・支出詳細とは別に扱う。import_batches に混ぜると、明細の「取り込み済みの期間」が狂うため。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import date

from agents.asset_csv import parse_asset_csv
from repositories.asset_history import History, load_history, replace_days
from repositories.household import ensure_household
from services import import_archive
from services.import_service import MAX_CSV_BYTES
from sqlalchemy.ext.asyncio import AsyncSession

# LINE と inbox から同時に来うるので、1 つずつ行う
_lock = asyncio.Lock()


@dataclass(frozen=True)
class AssetImportOutcome:
    first_day: date
    last_day: date
    inserted: int  # 日数
    updated: int
    unchanged: int


async def import_asset_csv(
    session: AsyncSession, household_id: str, raw: bytes, *, source: str
) -> AssetImportOutcome:
    """CSV にある日を入れ替えて commit する。CSV に無い日はそのまま残す。読めなければ ValueError。"""
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("ファイルが大きすぎます (5MB まで)")
    days = {d.day: d.amounts for d in parse_asset_csv(raw)}
    async with _lock:
        known = await load_history(session, household_id)
        changed = {day: amounts for day, amounts in days.items() if known.get(day) != amounts}
        if changed:
            await _save(session, household_id, raw, changed)
    updated = sum(day in known for day in changed)
    outcome = AssetImportOutcome(
        first_day=min(days),
        last_day=max(days),
        inserted=len(changed) - updated,
        updated=updated,
        unchanged=len(days) - len(changed),
    )
    _emit(outcome, household_id, source)
    return outcome


async def _save(session: AsyncSession, household_id: str, raw: bytes, changed: History) -> None:
    archive_name = import_archive.save(raw, hashlib.sha256(raw).hexdigest())
    try:
        await ensure_household(session, household_id)
        await replace_days(session, household_id, changed)
        await session.commit()
    except BaseException:
        await session.rollback()
        import_archive.discard(archive_name)
        raise


def _emit(outcome: AssetImportOutcome, household_id: str, source: str) -> None:
    from instrumentation import emit_business

    emit_business(
        domain="csv_import",
        action="asset_csv_imported",
        attributes={
            "source": source,
            "inserted": outcome.inserted,
            "updated": outcome.updated,
            "unchanged": outcome.unchanged,
        },
        user_id=household_id,
    )


def format_asset_outcome(outcome: AssetImportOutcome) -> str:
    label = f"資産推移 ({outcome.first_day:%Y/%m/%d}〜{outcome.last_day:%Y/%m/%d})"
    if not outcome.inserted and not outcome.updated:
        return f"{label} は取り込み済みです (前回と同じ内容)。"
    return f"{label} を取り込みました。新規 {outcome.inserted} 日・更新 {outcome.updated} 日"
