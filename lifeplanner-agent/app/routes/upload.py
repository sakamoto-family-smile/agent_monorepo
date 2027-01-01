"""POST /api/upload — Money Forward ME CSV を受け取り DB に取り込む。"""

from __future__ import annotations

from datetime import date

from agents.asset_csv import is_asset_csv
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from pydantic import BaseModel
from services.auth import get_household_id
from services.database import get_session_dep
from services.import_service import MAX_CSV_BYTES, import_csv
from services.receipts.statement import after_import
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/api", tags=["upload"])


class UploadResponse(BaseModel):
    household_id: str
    source_file: str
    encoding: str
    # applied / duplicate (取り込み済み) / held (取り消しが多すぎるので反映していない)
    status: str
    period_from: date | None
    period_to: date | None
    total_rows: int
    imported: int
    skipped_invalid: int
    duplicates_in_file: int
    inserted: int
    updated: int
    unchanged: int
    removed: int


@router.post("/upload", response_model=UploadResponse)
async def upload_csv(
    file: UploadFile = File(..., description="MF ME CSV (Shift-JIS/UTF-8)"),
    household_id: str = Depends(get_household_id),
    session: AsyncSession = Depends(get_session_dep),
) -> UploadResponse:
    raw = await file.read()
    if len(raw) > MAX_CSV_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large (>{MAX_CSV_BYTES} bytes)",
        )
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empty file",
        )

    if is_asset_csv(raw):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="資産推移の CSV は LINE か inbox から取り込んでください",
        )

    from instrumentation import emit_error

    try:
        outcome = await import_csv(
            session, household_id, raw, file_name=file.filename or "<upload>", source="api"
        )
    except ValueError as e:
        emit_error(error=e, category="validation", user_id=household_id, severity="WARN")
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e

    await after_import(session, household_id)
    parsed = outcome.parsed
    return UploadResponse(
        household_id=household_id,
        source_file=parsed.source_file,
        encoding=parsed.encoding,
        status=outcome.status,
        period_from=outcome.period.start if outcome.period else None,
        period_to=outcome.period.end if outcome.period else None,
        total_rows=parsed.total_rows,
        imported=parsed.imported,
        skipped_invalid=parsed.skipped_invalid,
        duplicates_in_file=parsed.duplicates_in_file,
        inserted=outcome.inserted,
        updated=outcome.updated,
        unchanged=outcome.unchanged,
        removed=outcome.removed,
    )
