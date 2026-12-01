"""評価サービス (llm-eval) 向けの内部 API (PROPOSAL-0018 / 0020)。レポート・絞り込みの点数の読み取り、
管理者への LINE 通知、予測帯を外れた分析の要因のニュースでの調べ。

`INTERNAL_API_TOKEN` を設定したときだけ main で組み込む。llm-eval は gateway の内部ネットワークから
`Authorization: Bearer <token>` を付けて呼ぶ。ローカルの Tailscale Funnel が外に出すのは `/api/line/` だけなので、
ここは外から届かない。
"""

from __future__ import annotations

import hmac
import logging
from datetime import date

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

import config
from services.database import list_reports_for_eval
from services.line_client import get_line_bot_client
from services.screening_repo import MAX_RUNS_PER_PAGE, list_runs_for_eval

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


class NewsCauseRequest(BaseModel):
    ticker: str = Field(min_length=1, max_length=20, pattern=r"^[0-9A-Za-z.\-^=]+$")
    company_name: str | None = Field(default=None, max_length=100)
    start: date
    end: date
    excess_return: float | None = None


@router.get("/reports", dependencies=[Depends(_require_token)])
async def reports_for_eval(
    since_id: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=MAX_LIMIT),
):
    """id が since_id より大きいレポートを古い順に返す。next_since_id で続きを取る。"""
    reports = await list_reports_for_eval(since_id=since_id, limit=limit)
    next_since_id = reports[-1]["id"] if reports else since_id
    return {"reports": reports, "next_since_id": next_since_id}


@router.get("/screens", dependencies=[Depends(_require_token)])
async def screens_for_eval(
    since_id: int = Query(default=0, ge=0),
    limit: int = Query(default=1, ge=1, le=MAX_RUNS_PER_PAGE),
):
    """id が since_id より大きい絞り込みの回を、銘柄ごとの点数つきで古い順に返す (PROPOSAL-0020)。

    1 回に約 1000 銘柄あるので、既定は 1 回ずつ。next_since_id で続きを取る。
    """
    runs = await list_runs_for_eval(since_id=since_id, limit=limit)
    next_since_id = runs[-1]["id"] if runs else since_id
    return {"runs": runs, "next_since_id": next_since_id}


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


@router.post("/news-cause", dependencies=[Depends(_require_token)])
async def news_cause(req: NewsCauseRequest):
    """期間中のニュースから、予測帯を外れた要因を 1 行で調べる。NEWS_CAUSE_MODEL が空なら 404。"""
    from agents.news_cause import explain_miss

    if not config.settings.news_cause_model:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if req.end < req.start:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="end < start")
    try:
        answer = await explain_miss(
            req.ticker, req.company_name or req.ticker, req.start, req.end, req.excess_return
        )
    except TimeoutError:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="timeout") from None
    return answer.as_dict()
