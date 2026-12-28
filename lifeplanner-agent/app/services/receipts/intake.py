"""LINE で送られたレシートの写真を受け取り、保存してから読み取る。"""

from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import UTC, date, datetime

from models.db import Receipt
from repositories.receipt import add_receipt, count_since, find_by_image
from services.line_client import LineBotClient, LineImageEvent
from services.line_reply import reply_or_push, show_loading
from services.receipts import store
from services.receipts.image import ImageError, shrink
from services.receipts.reader import ReceiptReader, get_receipt_reader
from services.receipts.reading import UNREAD, WAITING, Reply, describe, read_receipt, remove
from sqlalchemy.ext.asyncio import AsyncSession

DAILY_LIMIT = 30
# 大きな写真を同時にいくつも展開しない
_ONE_AT_A_TIME = asyncio.Semaphore(1)
# 今日受け取った枚数。レシートでなかった写真や取り消した写真は DB に残らないので、ここで数える
_received: dict[tuple[str, date], int] = {}

UNAVAILABLE = "いまはレシートを受け取れません (設定が足りません)。"
NOT_AN_IMAGE = "写真を開けませんでした。JPEG か PNG の写真を送ってください。"
STORAGE_FULL = {
    "limit": "写真の保存が上限に達したため、受け取れませんでした。上限を上げるか、古い写真を減らす必要があります。",
    "disk": "Mac mini のディスクの空きが少ないため、写真を受け取れませんでした。",
}
TOO_MANY = f"レシートは 1 日 {DAILY_LIMIT} 枚までです。続きは明日送ってください。"
STORAGE_WARNING = "※ 写真の保存が上限の 8 割を超えました。上限に達すると、新しい写真を受け取れなくなります。"


async def receive_photo(
    event: LineImageEvent, *, household_id: str, session: AsyncSession, line_client: LineBotClient
) -> None:
    started = time.monotonic()
    reader = get_receipt_reader()
    if reader is None:
        await line_client.reply_text(reply_token=event.reply_token, text=UNAVAILABLE)
        return
    await show_loading(line_client, event.line_user_id)
    reply = await _receive(event, household_id, session, line_client, reader)
    if reply is None:
        return
    await reply_or_push(
        line_client,
        event,
        reply.text,
        elapsed=time.monotonic() - started,
        quick_replies=reply.quick_replies,
    )


async def _take_slot(session: AsyncSession, household_id: str, now: datetime) -> bool:
    """今日の 1 枚分を取る。数えてから足すまでに await を挟まないので、同時に届いても上限を超えない。"""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    stored = await count_since(session, household_id, midnight.astimezone(UTC))
    key = (household_id, now.date())
    used = max(stored, _received.get(key, 0))
    if used >= DAILY_LIMIT:
        return False
    for old in [k for k in _received if k[1] != now.date()]:
        del _received[old]
    _received[key] = used + 1
    return True


async def _receive(
    event: LineImageEvent,
    household_id: str,
    session: AsyncSession,
    line_client: LineBotClient,
    reader: ReceiptReader,
) -> Reply | None:
    now = datetime.now().astimezone()
    if not await _take_slot(session, household_id, now):
        return Reply(TOO_MANY)
    async with _ONE_AT_A_TIME:
        photo = await line_client.get_message_content(message_id=event.message_id)
        sha256 = hashlib.sha256(photo).hexdigest()
        try:
            image = await asyncio.to_thread(shrink, photo)
        except ImageError:
            return Reply(NOT_AN_IMAGE)

    known = await find_by_image(session, household_id, sha256)
    if known is not None and known.status != UNREAD:
        if known.status == WAITING:
            return Reply("この写真はもう受け取っています。読み取れたら知らせます。")
        return Reply(f"この写真はもう保存してあります ({describe(known)})。")
    if known is not None:
        await remove(session, known)

    try:
        name = store.save(image, sha256)
    except store.StorageFullError as e:
        return Reply(STORAGE_FULL[str(e)])
    receipt = Receipt(
        household_id=household_id,
        image_name=name,
        image_sha256=sha256,
        status=WAITING,
        last_read_on=now.date(),
        sent_by=event.line_user_id,
        created_at=now.astimezone(UTC),
    )
    try:
        is_new = await add_receipt(session, receipt)
    except BaseException:  # DB に無い写真は、取り消しでは消せない
        store.discard(name)
        raise
    if not is_new:  # 同じ写真が同時に届いた
        store.discard(name)
        return None
    note = STORAGE_WARNING if store.crossed_warning(len(image)) else ""
    reply = await read_receipt(session, receipt, reader, today=now.date())
    if reply is None or not note:
        return reply
    return Reply(f"{reply.text}\n\n{note}", reply.quick_replies)
