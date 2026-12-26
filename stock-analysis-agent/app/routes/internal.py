"""評価サービス (llm-eval) 向けの内部 API (PROPOSAL-0018 / 0020)。レポート・絞り込みの点数・決算の数字の読み取り、
管理者への LINE 通知、予測帯を外れた分析の要因のニュースでの調べ、
学習の締め切りより後の期間の、過去の日付での分析と締め切りの確認 (PROPOSAL-0020 §4.5.1)。

`INTERNAL_API_TOKEN` を設定したときだけ main で組み込む。llm-eval は gateway の内部ネットワークから
`Authorization: Bearer <token>` を付けて呼ぶ。ローカルの Tailscale Funnel が外に出すのは `/api/line/` だけなので、
ここは外から届かない。
"""

from __future__ import annotations

import hmac
import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

import config
from services import fundamentals_repo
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


_TICKER_PATTERN = r"^[0-9A-Za-z.\-^=]+$"
JST = ZoneInfo("Asia/Tokyo")


class BackfillRequest(BaseModel):
    ticker: str = Field(min_length=1, max_length=20, pattern=_TICKER_PATTERN)
    as_of: date
    company_name: str | None = Field(default=None, max_length=100)


class ProbeItem(BaseModel):
    ticker: str = Field(min_length=1, max_length=20, pattern=_TICKER_PATTERN)
    name: str = Field(min_length=1, max_length=100)


class ProbeRequest(BaseModel):
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    items: list[ProbeItem] = Field(max_length=10)


def _require_backfill() -> None:
    if not config.settings.backfill_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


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


@router.get("/fundamentals", dependencies=[Depends(_require_token)])
async def fundamentals_for_eval(
    since_id: int = Query(default=0, ge=0),
    limit: int = Query(default=fundamentals_repo.MAX_ROWS_PER_PAGE, ge=1, le=fundamentals_repo.MAX_ROWS_PER_PAGE),
):
    """id が since_id より大きい決算の数字 (EDINET の書類 1 通ずつ、提出日付き) を古い順に返す (PROPOSAL-0020 PR3)。

    llm-eval が段 1 の版 2 の過去の検証と、個別部分の採点に使う。
    """
    rows = await fundamentals_repo.list_for_eval(since_id=since_id, limit=limit)
    next_since_id = rows[-1]["id"] if rows else since_id
    return {"fundamentals": rows, "next_since_id": next_since_id}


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


@router.post("/backfill", dependencies=[Depends(_require_token), Depends(_require_backfill)])
async def backfill(req: BackfillRequest):
    """1 銘柄を基準日の時点で分析する (run_kind=backfill)。分析が終わるまで返らない (数分)。

    BACKFILL_MIN_AS_OF (学習の締め切り + 余裕) より前と、今日以降の基準日は断る。
    """
    from agents.orchestrator import AnalysisLLMError
    from services.panel_runner import run_backfill_one

    today = datetime.now(JST).date()
    if req.as_of < date.fromisoformat(config.settings.backfill_min_as_of) or req.as_of >= today:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"as_of must be in [{config.settings.backfill_min_as_of}, {today})",
        )
    try:
        report_id = await run_backfill_one(req.ticker, req.as_of, req.company_name)
    except TimeoutError:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="timeout") from None
    except AnalysisLLMError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if report_id is None:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="analysis failed")
    return {"report_id": report_id}


@router.post("/cutoff-probe", dependencies=[Depends(_require_token), Depends(_require_backfill)])
async def cutoff_probe(req: ProbeRequest):
    """分析と同じモデルに、その月の騰落率と出来事を知っているかを尋ねる。突き合わせは llm-eval が行う。"""
    from agents import cutoff_probe as probe

    try:
        answer = await probe.ask(req.month, [(i.ticker, i.name) for i in req.items])
    except TimeoutError:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail="timeout") from None
    return answer.as_dict()
