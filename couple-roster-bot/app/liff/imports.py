"""取り込みの確認画面が呼ぶ API (PROPOSAL-0021 §4.4・§4.5)。認証は routes.py と同じ (LIFF の ID トークン)。

    GET  /api/liff/imports/{id}        下書き (確認が要る行だけ。変更なしの行は件数だけ)
    POST /api/liff/imports/{id}/apply  行ごとの扱いを受け取って確定 → シートを書き出し直す
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.importer import store
from app.importer.plan import Kind
from app.importer.service import apply_import
from app.liff.routes import DepsDep, UserDep, api_router
from app.repositories import entries as repo
from app.sheets.export import Status

logger = logging.getLogger(__name__)

MAX_DECISIONS = 10000
ENTRY_FIELDS = ("name", "kana", "postal_code", "address1", "address2", "relation", "side", "note")


class ApplyBody(BaseModel):
    # 行 id (文字列) → create | update | skip。送らなかった行は既定の扱い
    decisions: dict[str, str] = Field(default_factory=dict, max_length=MAX_DECISIONS)


def _error(code: str, message: str, http_status: int) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=http_status)


CLOSED_MESSAGES = {
    "applied": "この取り込みは確定済みです。",
    "expired": "この取り込みは期限（24 時間）が切れました。もう一度「取り込み」と送ってください。",
}


def _row_json(r: store.StoredRow, current: repo.Entry | None) -> dict[str, Any]:
    return {
        "id": r.id,
        "row_number": r.row_number,
        "kind": r.kind.value,
        "data": r.data,
        "raw": r.raw,
        "message": r.message,
        "matches": r.matches,
        "choices": [c.value for c in r.planned().choices()],
        "default_action": r.default_action.value if r.default_action else None,
        "current": {k: getattr(current, k) for k in ENTRY_FIELDS} if current else None,
    }


@api_router.get("/imports/{import_id}")
async def get_import(import_id: int, deps: DepsDep, _user: UserDep) -> Any:
    def run() -> tuple[store.ImportHeader, list[dict[str, Any]]]:
        with deps.engine.connect() as conn:
            head = store.header(conn, import_id, deps.clock())
            if head.status != "preview":
                return head, []
            stored = [r for r in store.rows(conn, import_id) if r.kind != Kind.UNCHANGED]
            current = repo.get_many(conn, sorted({r.entry_id for r in stored if r.entry_id}))
            return head, [_row_json(r, current.get(r.entry_id or -1)) for r in stored]

    try:
        head, rows = await run_in_threadpool(run)
    except store.ImportNotFound:
        return _error("not_found", "この取り込みは見つかりません。", status.HTTP_404_NOT_FOUND)
    if head.status != "preview":
        return _error(head.status, CLOSED_MESSAGES.get(head.status, "確定できません。"), status.HTTP_410_GONE)
    return {
        "import": {
            "id": head.id,
            "source": head.source,
            "created_by": deps.settings.display_name(head.created_by),
            "created_at": head.created_at.isoformat(),
            "summary": head.summary,
        },
        "rows": rows,
    }


@api_router.post("/imports/{import_id}/apply")
async def apply(import_id: int, body: ApplyBody, deps: DepsDep, user: UserDep) -> Any:
    decisions: dict[int, str] = {}
    for key, value in body.decisions.items():
        if not key.isdigit():
            return _error("invalid", "行の指定が正しくありません。", status.HTTP_422_UNPROCESSABLE_CONTENT)
        decisions[int(key)] = value

    def run() -> Any:
        return apply_import(deps.engine, deps.sheets, deps.settings, import_id, decisions, by=user, clock=deps.clock)

    try:
        applied = await run_in_threadpool(run)
    except store.ImportNotFound:
        return _error("not_found", "この取り込みは見つかりません。", status.HTTP_404_NOT_FOUND)
    except store.ImportClosed as e:
        return _error(e.status, CLOSED_MESSAGES.get(e.status, "確定できません。"), status.HTTP_410_GONE)
    except store.InvalidDecision as e:
        return _error("invalid", str(e), status.HTTP_422_UNPROCESSABLE_CONTENT)
    except store.StaleImport as e:
        return _error(
            "stale",
            f"{e.args[0]} 行目の人が、読み取りの後に変更・削除されました。もう一度「取り込み」と送ってください。",
            status.HTTP_409_CONFLICT,
        )
    export = applied.export
    return {
        "created": applied.result.created,
        "updated": applied.result.updated,
        "skipped": applied.result.skipped,
        "export": None
        if export is None
        else {"ok": export.status == Status.OK, "message": export.error or "; ".join(export.problems)},
    }
