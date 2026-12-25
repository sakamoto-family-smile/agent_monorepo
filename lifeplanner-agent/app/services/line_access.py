"""LINE で使ってよい人の判定と、共有の 1 世帯への紐付け (PROPOSAL-0022)。

許可リスト (ALLOWED_LINE_USER_IDS) に無い人には何も答えない。許可した人は全員、
LINE_HOUSEHOLD_ID の 1 世帯を見る。設定はテストで差し替えられるよう呼び出しのたびに読む。
"""

from __future__ import annotations

import hashlib
import logging

import config
from models.db import LineUserLink
from repositories.household import ensure_household
from repositories.line_link import create_link, delete_link, get_link
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_USER_HASH_LENGTH = 12


def is_allowed(line_user_id: str) -> bool:
    return line_user_id in config.settings.allowed_line_users


def user_hash(line_user_id: str) -> str:
    """ログ用。userId そのものは残さない。"""
    return hashlib.sha256(line_user_id.encode()).hexdigest()[:_USER_HASH_LENGTH]


def report_denied(line_user_id: str, *, check_type: str) -> None:
    """許可していない人からの操作を記録する (本文と userId は残さない)。"""
    from instrumentation import emit_security

    hashed = user_hash(line_user_id)
    logger.warning("LINE user is not allowed: %s (%s)", hashed, check_type)
    emit_security(
        guard_name="custom",  # スキーマが決まった名前しか受けないので、種類は check_type に入れる
        check_type=f"line_allowlist:{check_type}",
        action_taken="blocked",
        user_id=hashed,
    )


async def ensure_shared_link(
    session: AsyncSession, line_user_id: str
) -> tuple[LineUserLink, bool]:
    """共有の世帯への紐付けを返す。無ければ作る。戻り値の 2 つ目は「いま作ったか」。

    呼ぶ前に `is_allowed` を確かめること。
    """
    household_id = config.settings.line_household_id
    existing = await get_link(session, line_user_id)
    if existing is not None and existing.household_id == household_id:
        return existing, False

    try:
        if existing is not None:
            # 以前の自動作成の世帯や、設定を変える前の世帯に付いている場合は付け替える
            await delete_link(session, line_user_id)
        await ensure_household(session, household_id, name=household_id)
        link = await create_link(
            session, line_user_id=line_user_id, household_id=household_id
        )
        await session.commit()
        return link, True
    except IntegrityError:
        # 同じ人の別のイベントが先に作った
        await session.rollback()
        created = await get_link(session, line_user_id)
        if created is None:
            raise
        return created, False
