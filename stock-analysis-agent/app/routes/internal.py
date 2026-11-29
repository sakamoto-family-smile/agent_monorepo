"""評価サービス (llm-eval) 向けの読み取り専用 API (PROPOSAL-0018)。

`INTERNAL_API_TOKEN` を設定したときだけ main で組み込む。llm-eval は gateway の内部ネットワークから
`Authorization: Bearer <token>` を付けて呼ぶ。ローカルの Tailscale Funnel が外に出すのは `/api/line/` だけなので、
ここは外から届かない。
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

import config
from services.database import list_reports_for_eval

router = APIRouter(prefix="/internal", tags=["internal"])

MAX_LIMIT = 200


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
