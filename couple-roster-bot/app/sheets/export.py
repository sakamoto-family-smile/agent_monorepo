"""スプレッドシートへの書き出し (PROPOSAL-0021 §4.4)。

1. ドライブの共有先を確かめる (許可したアドレスとサービスアカウント以外・リンク共有があれば止める)
2. 「名簿」シートを読み、取り込んでいない変更があれば止める (force で捨てて進める)
3. 「名簿」シートを丸ごと書き換える (間柄 → ふりがな順。右端に id / version)

ネットワークを使う間は DB のトランザクションを開かない (SQLite の書き込みを止めないため)。
同時に 2 つ走らないよう、プロセスの中でロックを取る。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy.engine import Engine

from app.config import Settings
from app.db.tables import exports
from app.repositories import entries as repo
from app.sheets.client import Permission, SheetsClient, SheetsError
from app.sheets.layout import META_COLUMNS, Pending, build_rows, find_pending

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()


class Status(StrEnum):
    OK = "ok"
    NOT_CONFIGURED = "not_configured"
    BUSY = "busy"
    SHARED_TOO_WIDELY = "shared_too_widely"
    PENDING_CHANGES = "pending_changes"
    ERROR = "error"


@dataclass(frozen=True)
class ExportResult:
    status: Status
    row_count: int = 0
    url: str = ""
    problems: tuple[str, ...] = ()
    pending: Pending = field(default_factory=Pending)
    error: str = ""


def share_problems(perms: list[Permission], allowed: frozenset[str], account: str | None) -> list[str]:
    """許可していない共有先 (人に見せる説明)。空なら問題なし。"""
    ok = allowed | ({account} if account else set())
    problems = []
    for p in perms:
        if p.type == "anyone":
            problems.append("リンクを知っている全員が見られる設定")
        elif p.type == "domain":
            problems.append("組織 (ドメイン) の全員への共有")
        elif not p.email or p.email not in ok:
            problems.append(f"{p.email or '(アドレス不明)'} への共有")
    return problems


def _record(engine: Engine, by: str, started: datetime, now: datetime, result: ExportResult) -> None:
    message = result.error or "; ".join(result.problems) or None
    if result.pending.total:
        message = f"pending rows: {result.pending.total}"
    with engine.begin() as conn:
        conn.execute(
            exports.insert().values(
                requested_by=by,
                started_at=started,
                finished_at=now,
                status=result.status.value,
                row_count=result.row_count or None,
                message=message,
            )
        )


def _error_text(e: SheetsError) -> str:
    if e.status == 403:
        return "スプレッドシートにアクセスできません。サービスアカウントのアドレスを「編集者」で共有してください。"
    if e.status == 404:
        return "スプレッドシートが見つかりません。SHEETS_SPREADSHEET_ID を確かめてください。"
    return f"Google の API がエラーを返しました（{e.status}）。少し待ってからもう一度送ってください。"


def _export(engine: Engine, client: SheetsClient, settings: Settings, *, force: bool) -> ExportResult:
    sid, sheet = settings.sheets_spreadsheet_id, settings.sheets_sheet_name
    problems = share_problems(client.permissions(sid), settings.sheets_allowed_share_emails, client.account_email())
    if problems:
        return ExportResult(Status.SHARED_TOO_WIDELY, url=settings.sheets_url, problems=tuple(problems))
    with engine.connect() as conn:
        people = repo.all_active(conn)
    if not force:
        pending = find_pending(client.read(sid, sheet), {e.id: e for e in people})
        if pending.total:
            return ExportResult(Status.PENDING_CHANGES, url=settings.sheets_url, pending=pending)
    rows = build_rows(people, settings.tz)
    client.replace(sid, sheet, rows, META_COLUMNS)
    return ExportResult(Status.OK, row_count=len(people), url=settings.sheets_url)


def run_export(
    engine: Engine,
    client: SheetsClient | None,
    settings: Settings,
    *,
    by: str,
    clock,
    force: bool = False,
) -> ExportResult:
    if client is None:
        return ExportResult(Status.NOT_CONFIGURED)
    if not _LOCK.acquire(blocking=False):
        return ExportResult(Status.BUSY)
    started = clock()
    try:
        try:
            result = _export(engine, client, settings, force=force)
        except SheetsError as e:
            logger.warning("export failed: %s", e)
            result = ExportResult(Status.ERROR, url=settings.sheets_url, error=_error_text(e))
        except Exception as e:  # 通信の失敗など。記録して知らせる
            logger.exception("export failed")
            result = ExportResult(Status.ERROR, error=f"書き出しに失敗しました（{type(e).__name__}）。")
        _record(engine, by, started, clock(), result)
        logger.info("export finished status=%s rows=%s", result.status.value, result.row_count)
        return result
    finally:
        _LOCK.release()
