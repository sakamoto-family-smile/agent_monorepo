"""POST /api/line/webhook — LINE Messaging API からのコールバックを処理する。

設計:
  - 認証情報 (LINE_CHANNEL_SECRET / LINE_CHANNEL_ACCESS_TOKEN) 未設定時は 503
  - 署名 (X-Line-Signature) 検証で失敗したら 401
  - 許可リスト (ALLOWED_LINE_USER_IDS) に無い人のイベントは、返事をせずに捨てる
  - LINE にはすぐ 200 を返し、処理は応答のあとに 1 件ずつ行う (LINE 側の時間切れと再送を避ける)。
    再送されたイベントは webhookEventId で見分けて捨てる
"""

from __future__ import annotations

import logging

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Request,
    status,
)
from repositories.processed_event import claim_event
from services import database
from services.line_access import is_allowed, report_denied, user_hash
from services.line_client import (
    InvalidSignatureError,
    LineBotClient,
    LineEvent,
    get_line_bot_client,
)
from services.line_handler import HandlerDeps, handle_event
from services.llm_client import LLMClient, get_llm_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/line", tags=["line"])

# Webhook にはファイルの中身は入らないので、これより大きい本文は LINE からのものではない
MAX_BODY_BYTES = 1024 * 1024

ERROR_REPLY = "処理中にエラーが起きました。少し待ってからもう一度送ってください。"


def _require_line_client() -> LineBotClient:
    client = get_line_bot_client()
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "LINE integration is not configured "
                "(LINE_CHANNEL_SECRET / LINE_CHANNEL_ACCESS_TOKEN missing)"
            ),
        )
    return client


async def _read_limited_body(request: Request) -> bytes:
    """上限を超えた時点で読むのをやめる (Content-Length は信用しない)。"""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Request body too large")
    return body


async def _reply_error(event: LineEvent, line_client: LineBotClient) -> None:
    try:
        await line_client.reply_text(reply_token=event.reply_token, text=ERROR_REPLY)
    except Exception as e:
        # 応答済みの reply token などでは失敗する。元のエラーは記録済み
        logger.warning("LINE error reply failed: %s", type(e).__name__)


async def _process_event(
    event: LineEvent, line_client: LineBotClient, llm: LLMClient
) -> str:
    """1 件を処理して結果 ("handled" / "duplicate" / "failed") を返す。例外は外に出さない。"""
    from instrumentation import emit_error

    try:
        async with database.session_scope() as session:
            if event.webhook_event_id and not await claim_event(
                session, event.webhook_event_id
            ):
                return "duplicate"
            await handle_event(
                event,
                HandlerDeps(session=session, line_client=line_client, llm_client=llm),
            )
        return "handled"
    except Exception as e:
        # イベントには本文が入っているので、種類と userId のハッシュだけを残す
        logger.exception(
            "LINE event handler failed: type=%s user=%s",
            event.event_type,
            user_hash(event.line_user_id),
        )
        # 例外の文にも入力の値が入りうるので、種類だけを送る
        emit_error(error=e, category="internal", include_message=False)
    await _reply_error(event, line_client)
    return "failed"


async def _process_events(
    events: list[LineEvent], line_client: LineBotClient, llm: LLMClient
) -> None:
    from instrumentation import emit_business

    results = [await _process_event(ev, line_client, llm) for ev in events]
    counts = {name: results.count(name) for name in ("handled", "duplicate", "failed")}
    logger.info("LINE webhook processed: %s", counts)
    emit_business(
        domain="line",
        action="webhook_processed",
        attributes={"received": len(events), **counts},
    )


@router.post("/webhook")
async def line_webhook(
    request: Request,
    background: BackgroundTasks,
    x_line_signature: str | None = Header(default=None, alias="X-Line-Signature"),
    llm: LLMClient = Depends(get_llm_client),
) -> dict[str, int]:
    line_client = _require_line_client()

    if not x_line_signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-Line-Signature header",
        )

    body = await _read_limited_body(request)

    try:
        events = line_client.parse_events(body=body, signature=x_line_signature)
    except InvalidSignatureError as e:
        logger.warning("LINE webhook: invalid signature")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid LINE signature",
        ) from e

    accepted = [ev for ev in events if is_allowed(ev.line_user_id)]
    for ev in events:
        if not is_allowed(ev.line_user_id):
            report_denied(ev.line_user_id, check_type="webhook")

    if accepted:
        background.add_task(_process_events, accepted, line_client, llm)
    return {"received": len(events), "accepted": len(accepted)}
