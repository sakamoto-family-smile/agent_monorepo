"""時間のかかる処理のあとの返信。reply token が切れていれば push で送る。"""

from __future__ import annotations

import logging

from services.line_client import LineBotClient, LineEvent, LinkButton

logger = logging.getLogger(__name__)

_LOADING_SEC = 60  # LINE の上限
_REPLY_TOKEN_SEC = 50  # reply token は約 1 分で切れる


async def show_loading(line_client: LineBotClient, line_user_id: str) -> None:
    try:
        await line_client.show_loading(line_user_id=line_user_id, seconds=_LOADING_SEC)
    except Exception as e:  # 表示が出ないだけなので、処理のほうを続ける
        logger.warning("LINE loading indicator failed: %s", type(e).__name__)


async def reply_or_push(
    line_client: LineBotClient,
    event: LineEvent,
    text: str,
    *,
    elapsed: float,
    quick_replies: tuple[str, ...] = (),
    link: LinkButton | None = None,
) -> None:
    """elapsed はイベントを受けてからの秒数。"""
    if elapsed < _REPLY_TOKEN_SEC:
        try:
            await line_client.reply_text(
                reply_token=event.reply_token, text=text, quick_replies=quick_replies, link=link
            )
            return
        except Exception as e:
            logger.warning("LINE reply failed; sending as push: %s", type(e).__name__)
    await line_client.push_text(
        line_user_id=event.line_user_id, text=text, quick_replies=quick_replies, link=link
    )
