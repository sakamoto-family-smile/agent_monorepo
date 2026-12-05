"""POST /api/line/webhook — LINE からのイベントを受ける (Funnel で公開する)。

- 署名が合わなければ 401。許可リストにない userId は黙って捨てる (返事もしない。ログには userId のハッシュだけ)
- 同じ webhookEventId は 2 回目以降を処理しない (processed_events)
- reply はレスポンスを返したあとに送る。再送されたイベントには reply しない (reply トークンが使えないため)
- ログに名前・住所・トークの本文は出さない
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any

import sqlalchemy as sa
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError

from app import handlers
from app.db.tables import processed_events
from app.deps import Deps
from app.line.events import InvalidSignatureError, LineEvent, parse_body, verify
from app.line.messages import text

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/line")

# LINE の webhook の本文は数 KB。公開しているので、署名を確かめる前に大きな本文を読み込まない
MAX_BODY_BYTES = 1024 * 1024
ERROR_REPLY = "⚠️ 処理の途中でエラーが起きました。少し待ってからもう一度送ってください。"


def user_hash(user_id: str | None) -> str:
    return hashlib.sha256((user_id or "").encode()).hexdigest()[:12]


async def _read_limited(request: Request) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")
        chunks.append(chunk)
    return b"".join(chunks)


def process_event(deps: Deps, ev: LineEvent) -> handlers.Result | None:
    """1 つのトランザクションで「処理済み」の印と処理をする。処理済みなら None。"""
    try:
        with deps.engine.begin() as conn:
            seen = conn.execute(
                sa.select(processed_events.c.webhook_event_id).where(
                    processed_events.c.webhook_event_id == ev.webhook_event_id
                )
            ).first()
            if seen:
                return None
            # 同時に同じイベントが届いたときは、ここの一意制約で片方が IntegrityError になる
            conn.execute(
                processed_events.insert().values(webhook_event_id=ev.webhook_event_id, processed_at=deps.clock())
            )
            return handlers.handle(conn, ev, deps)
    except IntegrityError:
        return None


async def _reply(deps: Deps, reply_token: str, messages: list[dict[str, Any]]) -> None:
    try:
        await deps.line.reply(reply_token, messages)
    except Exception:  # 返事の失敗で DB は変わらない
        logger.exception("LINE reply failed")


@router.post("/webhook")
async def webhook(
    request: Request,
    background: BackgroundTasks,
    x_line_signature: str | None = Header(default=None, alias="X-Line-Signature"),
) -> dict[str, str]:
    deps: Deps = request.app.state.deps
    if not deps.settings.line_configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "LINE is not configured")
    if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")
    body = await _read_limited(request)
    try:
        verify(body, x_line_signature, deps.settings.line_channel_secret)
    except InvalidSignatureError as e:
        logger.warning("invalid LINE signature")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature") from e

    for ev in parse_body(body):
        if ev.user_id is None or ev.user_id not in deps.settings.allowed_users:
            logger.info("dropped event from non-allowed source (user=%s)", user_hash(ev.user_id))
            continue
        try:
            result = await run_in_threadpool(process_event, deps, ev)
            if isinstance(result, handlers.Background):
                # 写真の読み取りは時間がかかるので、レスポンスを返してから動かす (結果は push で送る)
                background.add_task(result.task)
                result = result.reply
            # 書き出しのようにネットワークを使う処理は、DB のトランザクションを閉じてから動かす
            messages = await run_in_threadpool(result.run) if isinstance(result, handlers.Later) else result
        except Exception:  # 1 件の失敗で残りのイベントを落とさない。LINE には 200 を返す (再送の嵐を防ぐ)
            logger.exception("failed to handle event type=%s", ev.type)
            messages = [text(ERROR_REPLY)]
        if messages is None:
            logger.info("duplicate event skipped")
            continue
        if messages and ev.reply_token and not ev.is_redelivery:
            background.add_task(_reply, deps, ev.reply_token, messages)
    return {}
