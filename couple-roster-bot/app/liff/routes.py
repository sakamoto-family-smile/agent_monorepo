"""LIFF のフォーム (登録・編集・削除) と、フォームが呼ぶ JSON API (PROPOSAL-0021 §4.5)。

- `GET /liff/form.html` は LIFF ID を埋め込んだ静的 HTML
- `/api/liff/*` は `Authorization: Bearer <LIFF の ID トークン>` を LINE の verify API で確かめ、
  許可リストの二人だけを通す。誰が変更したかはトークンの userId で記録する (フォームから送られた値は信じない)
- 更新・削除は `version` が一致したときだけ (もう一人の変更を上書きしない)
- 削除されていない人と「同じ人」になる保存は、`confirm_duplicate: true` が無ければ 409 で候補を返す
- ログに名前・住所を出さない (id と件数だけ)
"""
from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app import roster
from app.dedupe import LEVEL_LABEL
from app.deps import Deps
from app.domain import RELATIONS, SIDES, EntryInput, ValidationError
from app.liff.auth import IdTokenError
from app.repositories import entries as repo

logger = logging.getLogger(__name__)

page_router = APIRouter(prefix="/liff")
api_router = APIRouter(prefix="/api/liff")

FORM_PATH = Path(__file__).resolve().parents[1] / "ui" / "form.html"
# 入力の上限は domain.py で検証する。ここは大きすぎる本文を弾くための緩い上限
MAX_FIELD = 2000

# LIFF SDK (static.line-scdn.net) と、それが呼ぶ LINE の API、郵便番号の補完 (zipcloud) だけを許す
CSP = (
    "default-src 'none'; "
    "script-src 'nonce-{nonce}' https://static.line-scdn.net; "
    "style-src 'nonce-{nonce}'; "
    "img-src 'self' data: https://profile.line-scdn.net; "
    "connect-src 'self' https://api.line.me https://access.line.me https://liffsdk.line-scdn.net "
    "https://zipcloud.ibsnet.co.jp; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _deps(request: Request) -> Deps:
    return request.app.state.deps


DepsDep = Annotated[Deps, Depends(_deps)]


def _require_liff(deps: Deps) -> None:
    if not deps.settings.liff_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "LIFF is not configured")


async def current_user(deps: DepsDep, authorization: Annotated[str | None, Header()] = None) -> str:
    """ID トークンを確かめ、許可リストの userId を返す。"""
    _require_liff(deps)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
    try:
        user = await deps.verifier.verify(token.strip(), deps.settings.line_login_channel_id)
    except IdTokenError as e:
        logger.warning("LIFF id token rejected: %s", e)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid id token") from e
    if user.user_id not in deps.settings.allowed_users:
        logger.info("LIFF request from non-allowed user")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not allowed")
    return user.user_id


UserDep = Annotated[str, Depends(current_user)]


# ── 入出力の形 ─────────────────────────────────────────────────────────────


class EntryBody(BaseModel):
    name: str | None = Field(default=None, max_length=MAX_FIELD)
    kana: str | None = Field(default=None, max_length=MAX_FIELD)
    postal_code: str | None = Field(default=None, max_length=MAX_FIELD)
    address1: str | None = Field(default=None, max_length=MAX_FIELD)
    address2: str | None = Field(default=None, max_length=MAX_FIELD)
    relation: str | None = Field(default=None, max_length=MAX_FIELD)
    side: str | None = Field(default=None, max_length=MAX_FIELD)
    note: str | None = Field(default=None, max_length=MAX_FIELD)

    def to_input(self) -> EntryInput:
        return EntryInput.validate(**self.model_dump(include=set(EntryBody.model_fields)))


class CreateBody(EntryBody):
    confirm_duplicate: bool = False


class UpdateBody(EntryBody):
    version: int = Field(ge=1)
    confirm_duplicate: bool = False


class CheckBody(EntryBody):
    # 編集中の本人 (比べる相手から外す)
    id: int | None = None


def _error(code: str, message: str, http_status: int, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, "message": message, **extra}, status_code=http_status)


def _entry_json(e: repo.Entry, deps: Deps) -> dict[str, Any]:
    return {
        "id": e.id,
        "name": e.name,
        "kana": e.kana,
        "postal_code": e.postal_code,
        "address1": e.address1,
        "address2": e.address2,
        "relation": e.relation,
        "side": e.side,
        "note": e.note,
        "version": e.version,
        "updated_by": deps.settings.display_name(e.updated_by),
        "updated_at": e.updated_at.isoformat(),
    }


def _hit_json(h: roster.DuplicateHit) -> dict[str, Any]:
    c = h.candidate
    return {
        "id": c.id,
        "name": c.name,
        "kana": c.kana,
        "postal_code": c.postal_code,
        "address1": c.address1,
        "relation": c.relation,
        "deleted": c.deleted,
        "level": h.level.value,
        "label": LEVEL_LABEL[h.level],
        "reasons": list(h.reasons),
    }


def _validate(body: EntryBody) -> EntryInput | JSONResponse:
    try:
        return body.to_input()
    except ValidationError as e:
        return _error("invalid", str(e), status.HTTP_422_UNPROCESSABLE_CONTENT)


DUPLICATE_MESSAGE = "同じ人がすでに登録されています。内容を確かめてください。"
CONFLICT_MESSAGE = "フォームを開いた後に、この人の内容が変更されました。開き直してから直してください。"
NOT_FOUND_MESSAGE = "この人は見つかりません（削除された可能性があります）。"


# ── フォーム (HTML) ───────────────────────────────────────────────────────


@page_router.get("/form.html", response_class=HTMLResponse)
async def form_page(deps: DepsDep) -> HTMLResponse:
    _require_liff(deps)
    nonce = secrets.token_urlsafe(16)
    # LIFF ID は管理者が設定する値だが、念のため JSON として埋め込み、</script> を作れないようにする
    liff_id = json.dumps(deps.settings.liff_id).replace("<", "\\u003c")
    html = (
        FORM_PATH.read_text(encoding="utf-8").replace("{{LIFF_ID_JSON}}", liff_id).replace("{{NONCE}}", nonce)
    )
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": CSP.format(nonce=nonce),
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ── API ──────────────────────────────────────────────────────────────────


@api_router.get("/options")
async def options(_user: UserDep) -> dict[str, Any]:
    return {"relations": list(RELATIONS), "sides": list(SIDES)}


@api_router.get("/entries/{entry_id}")
async def get_entry(entry_id: int, deps: DepsDep, _user: UserDep) -> Any:
    def run() -> repo.Entry | None:
        with deps.engine.connect() as conn:
            return repo.get(conn, entry_id)

    entry = await run_in_threadpool(run)
    if entry is None:
        return _error("not_found", NOT_FOUND_MESSAGE, status.HTTP_404_NOT_FOUND)
    return {"entry": _entry_json(entry, deps)}


@api_router.post("/entries/check")
async def check_entry(body: CheckBody, deps: DepsDep, _user: UserDep) -> Any:
    """保存前の重複の判定 (DB は変えない)。入力の誤りもここで返す。"""
    inp = _validate(body)
    if isinstance(inp, JSONResponse):
        return inp

    def run() -> list[roster.DuplicateHit]:
        with deps.engine.connect() as conn:
            return roster.check_duplicates(conn, inp, exclude_id=body.id)

    hits = await run_in_threadpool(run)
    return {"duplicates": [_hit_json(h) for h in hits]}


@api_router.post("/entries", status_code=status.HTTP_201_CREATED)
async def create_entry(body: CreateBody, deps: DepsDep, user: UserDep) -> Any:
    inp = _validate(body)
    if isinstance(inp, JSONResponse):
        return inp

    def run() -> repo.Entry | list[roster.DuplicateHit]:
        with deps.engine.begin() as conn:
            hits = roster.check_duplicates(conn, inp)
            blocking = roster.blocking_hits(hits)
            if blocking and not body.confirm_duplicate:
                return blocking
            return repo.create(conn, inp, user, deps.clock())

    result = await run_in_threadpool(run)
    if isinstance(result, list):
        return _error(
            "duplicate", DUPLICATE_MESSAGE, status.HTTP_409_CONFLICT, duplicates=[_hit_json(h) for h in result]
        )
    logger.info("entry created id=%s", result.id)
    return {"entry": _entry_json(result, deps)}


@api_router.put("/entries/{entry_id}")
async def update_entry(entry_id: int, body: UpdateBody, deps: DepsDep, user: UserDep) -> Any:
    inp = _validate(body)
    if isinstance(inp, JSONResponse):
        return inp

    def run() -> repo.Entry | list[roster.DuplicateHit]:
        with deps.engine.begin() as conn:
            blocking = roster.blocking_hits(roster.check_duplicates(conn, inp, exclude_id=entry_id))
            if blocking and not body.confirm_duplicate:
                return blocking
            return repo.update(conn, entry_id, inp, user, deps.clock(), expected_version=body.version)

    try:
        result = await run_in_threadpool(run)
    except repo.EntryNotFound:
        return _error("not_found", NOT_FOUND_MESSAGE, status.HTTP_404_NOT_FOUND)
    except repo.VersionConflict:
        return _error("conflict", CONFLICT_MESSAGE, status.HTTP_409_CONFLICT)
    if isinstance(result, list):
        return _error(
            "duplicate", DUPLICATE_MESSAGE, status.HTTP_409_CONFLICT, duplicates=[_hit_json(h) for h in result]
        )
    logger.info("entry updated id=%s", entry_id)
    return {"entry": _entry_json(result, deps)}


@api_router.delete("/entries/{entry_id}")
async def delete_entry(entry_id: int, version: int, deps: DepsDep, user: UserDep) -> Any:
    def run() -> None:
        with deps.engine.begin() as conn:
            repo.delete(conn, entry_id, user, deps.clock(), expected_version=version)

    try:
        await run_in_threadpool(run)
    except repo.EntryNotFound:
        return _error("not_found", NOT_FOUND_MESSAGE, status.HTTP_404_NOT_FOUND)
    except repo.VersionConflict:
        return _error("conflict", CONFLICT_MESSAGE, status.HTTP_409_CONFLICT)
    logger.info("entry deleted id=%s", entry_id)
    return {"deleted": entry_id}


@api_router.post("/entries/{entry_id}/restore")
async def restore_entry(entry_id: int, deps: DepsDep, user: UserDep) -> Any:
    def run() -> repo.Entry:
        with deps.engine.begin() as conn:
            return repo.restore(conn, entry_id, user, deps.clock())

    try:
        entry = await run_in_threadpool(run)
    except repo.EntryNotFound:
        return _error("not_found", "削除済みの人の中に見つかりません。", status.HTTP_404_NOT_FOUND)
    logger.info("entry restored id=%s", entry_id)
    return {"entry": _entry_json(entry, deps)}
