"""GET /health — DB と、最後の取り込み・最後のバックアップの時刻。"""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Response, status
from pydantic import BaseModel
from repositories.import_batch import last_applied
from services import backup, database
from utils.time import as_utc

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


class HealthOut(BaseModel):
    status: str
    service: str = "lifeplanner-agent"
    db: str
    last_import_at: datetime | None = None
    last_backup_at: datetime | None = None


def _last_backup_at() -> datetime | None:
    latest = backup.latest_backup()
    if latest is None:
        return None
    return datetime.fromtimestamp(latest.stat().st_mtime).astimezone()


@router.get("/health", response_model=HealthOut)
async def health(response: Response) -> HealthOut:
    try:
        async with database.session_scope() as session:
            last_import = await last_applied(session)
    except Exception:
        logger.exception("health check failed: db")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthOut(status="error", db="error")
    return HealthOut(
        status="ok",
        db="ok",
        last_import_at=as_utc(last_import.created_at) if last_import else None,
        last_backup_at=_last_backup_at(),
    )
