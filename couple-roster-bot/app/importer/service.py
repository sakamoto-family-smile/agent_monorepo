"""取り込みの流れ: 読み取り → 下書き (確認画面) → 確定 → 書き出し直し (PROPOSAL-0021 §4.4)。

ネットワーク (スプレッドシート) を使う間は DB のトランザクションを開かない。
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy.engine import Engine

from app import backup
from app.config import Settings
from app.importer import store
from app.importer.plan import plan_rows
from app.importer.reader import TableError, read_table
from app.repositories import entries as repo
from app.sheets.client import SheetsClient, SheetsError
from app.sheets.export import ExportResult, error_text, run_export, share_problems

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


class PrepareStatus(StrEnum):
    OK = "ok"
    NOT_CONFIGURED = "not_configured"
    SHARED_TOO_WIDELY = "shared_too_widely"
    EMPTY = "empty"
    INVALID_TABLE = "invalid_table"
    ERROR = "error"


@dataclass(frozen=True)
class Prepared:
    status: PrepareStatus
    import_id: int | None = None
    summary: dict[str, int] = field(default_factory=dict)
    message: str = ""
    problems: tuple[str, ...] = ()

    @property
    def has_changes(self) -> bool:
        return any(self.summary.get(k, 0) for k in ("new", "update", "duplicate"))


def prepare_table(
    engine: Engine, table: Sequence[Sequence[str]], *, source: str, by: str, now: datetime, max_rows: int
) -> Prepared:
    try:
        rows = read_table(table, max_rows=max_rows)
    except TableError as e:
        return Prepared(PrepareStatus.INVALID_TABLE, message=str(e))
    if not rows:
        return Prepared(PrepareStatus.EMPTY, message="取り込む行がありません")
    with engine.begin() as conn:
        store.expire_old(conn, now)
        people = {e.id: e for e in repo.all_active(conn)}
        planned = plan_rows(rows, people, repo.candidates(conn, include_deleted=True))
        import_id = store.save(conn, source, by, now, planned)
        head = store.header(conn, import_id, now)
    logger.info("import prepared id=%s rows=%d", import_id, len(planned))
    return Prepared(PrepareStatus.OK, import_id=import_id, summary=head.summary)


def prepare_sheet(
    engine: Engine, client: SheetsClient | None, settings: Settings, *, by: str, clock: Clock
) -> Prepared:
    if client is None:
        return Prepared(PrepareStatus.NOT_CONFIGURED)
    sid = settings.sheets_spreadsheet_id
    try:
        problems = share_problems(
            client.permissions(sid), settings.sheets_allowed_share_emails, client.account_email()
        )
        if problems:
            return Prepared(PrepareStatus.SHARED_TOO_WIDELY, problems=tuple(problems))
        table = client.read(sid, settings.sheets_sheet_name)
    except SheetsError as e:
        logger.warning("import read failed: %s", e)
        return Prepared(PrepareStatus.ERROR, message=error_text(e))
    return prepare_table(engine, table, source="sheet", by=by, now=clock(), max_rows=settings.import_max_rows)


@dataclass(frozen=True)
class Applied:
    result: store.ApplyResult
    export: ExportResult | None


def apply_import(
    engine: Engine,
    sheets: SheetsClient | None,
    settings: Settings,
    import_id: int,
    decisions: Mapping[int, str],
    *,
    by: str,
    clock: Clock,
) -> Applied:
    """確定する。下書きの問題は store の例外 (ImportNotFound / ImportClosed / InvalidDecision / StaleImport)。"""
    with engine.connect() as conn:
        head = store.header(conn, import_id, clock())
    if head.status != "preview":
        raise store.ImportClosed(head.status)
    backup.snapshot_before_import(settings, import_id)
    with engine.begin() as conn:
        result = store.apply(conn, import_id, decisions, by, clock())
    logger.info("import applied id=%s created=%d updated=%d", import_id, result.created, result.updated)
    exported = None
    if head.source == "sheet" and (result.created or result.updated):
        # 新しい行にも id / version を付けるため、シートを書き出し直す (シートの内容はいま取り込んだので捨ててよい)
        exported = run_export(engine, sheets, settings, by=by, clock=clock, force=True)
    return Applied(result=result, export=exported)
