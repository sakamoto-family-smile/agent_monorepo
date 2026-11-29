"""評価サービス (llm-eval) 向けの内部 API (PROPOSAL-0018)。レポートの読み取りと、管理者への LINE 通知。

`INTERNAL_API_TOKEN` を設定したときだけ main で組み込む。llm-eval は gateway の内部ネットワークから
`Authorization: Bearer <token>` を付けて呼ぶ。ローカルの Tailscale Funnel が外に出すのは `/api/line/` だけなので、
ここは外から届かない。
"""

from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

import config
from services.database import list_reports_for_eval
from services.line_client import get_line_bot_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal", tags=["internal"])

MAX_LIMIT = 200
# LINE のテキストメッセージの上限は 5000 文字
MAX_NOTICE_CHARS = 5000


def _require_token(authorization: str | None = Header(default=None)) -> None:
    # テストや再読み込みで settings が差し替わっても、その時点の値を見る
    expected = config.settings.internal_api_token
    if not expected:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid token")


@router.get("/reports", dependencies=[Depends(_require_token)])
async def reports_for_eval(
    since_id: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=MAX_LIMIT),
):
    """id が since_id より大きいレポートを古い順に返す。next_since_id で続きを取る。"""
    reports = await list_reports_for_eval(since_id=since_id, limit=limit)
    next_since_id = reports[-1]["id"] if reports else since_id
    return {"reports": reports, "next_since_id": next_since_id}


class Notice(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_NOTICE_CHARS)


@router.post("/notify", dependencies=[Depends(_require_token)])
async def notify_admins(notice: Notice):
    """llm-eval のドリフト検査・週次まとめを、監視の通知先 (HEALTH_NOTIFY_USER_IDS) に LINE で送る。

    LINE のトークンをエージェントの外に出さないため、llm-eval は送り先も文面もここに預ける。
    """
    user_ids = config.settings.health_notify_user_id_list
    client = get_line_bot_client()
    if client is None or not user_ids:
        logger.warning("LINE or HEALTH_NOTIFY_USER_IDS is not configured; eval notice was not sent")
        return {"sent": 0}
    for user_id in user_ids:
        await client.push_text(to=user_id, text=notice.text)
    return {"sent": len(user_ids)}
