"""フォームが写真の読み取りの下書きを読む API (PROPOSAL-0021 §4.6)。認証は routes.py と同じ (LIFF の ID トークン)。

    GET /api/liff/ocr/{id}   読み取った人 (最大 5 人)。フォームはそのうち 1 人を入れて開く

下書きは読むだけ。保存は通常の POST /api/liff/entries (重複の判定つき) で行う。
"""
from __future__ import annotations

from typing import Any

from fastapi import status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.liff.routes import DepsDep, UserDep, api_router
from app.ocr import store


def _error(code: str, message: str, http_status: int) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=http_status)


@api_router.get("/ocr/{draft_id}")
async def get_draft(draft_id: int, deps: DepsDep, _user: UserDep) -> Any:
    def run() -> store.Draft:
        with deps.engine.connect() as conn:
            return store.get(conn, draft_id, deps.clock())

    try:
        draft = await run_in_threadpool(run)
    except store.DraftNotFound:
        return _error("not_found", "この読み取り結果は見つかりません。", status.HTTP_404_NOT_FOUND)
    except store.DraftExpired:
        return _error(
            "expired",
            "この読み取り結果は期限（24 時間）が切れました。もう一度写真を送ってください。",
            status.HTTP_410_GONE,
        )
    return {
        "draft": {
            "id": draft.id,
            "created_by": deps.settings.display_name(draft.created_by),
            "created_at": draft.created_at.isoformat(),
        },
        "people": [{**p.to_json(), "label": p.label} for p in draft.people],
    }
