"""許可した人全員への push 通知。"""

from __future__ import annotations

import logging

import config
from services.line_access import user_hash
from services.line_client import get_line_bot_client

logger = logging.getLogger(__name__)


async def push_to_household(text: str, quick_replies: tuple[str, ...] = ()) -> int:
    """送れた人数を返す。1 人に送れなくても、ほかの人には送る。"""
    client = get_line_bot_client()
    if client is None:
        return 0
    sent = 0
    for line_user_id in config.settings.allowed_line_users:
        try:
            await client.push_text(line_user_id=line_user_id, text=text, quick_replies=quick_replies)
            sent += 1
        except Exception as e:
            # 例外の文には宛先が入りうるので、種類だけを残す
            logger.warning("LINE push failed: %s (%s)", user_hash(line_user_id), type(e).__name__)
    return sent
