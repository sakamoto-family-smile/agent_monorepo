"""LIFF (LINE Front-end Framework) 連携ルート。

エンドポイント:
  - `GET /liff/link.html` — LIFF ページ配信。フロントで `liff.getIDToken()` を呼び、
    `/api/line/liff-login` に POST する
  - `POST /api/line/liff-login` — ID トークンを LINE verify API で検証し、
    許可リストにある人の LINE userId を共有の世帯に紐付ける

設計:
  - LIFF_ID / LINE_LOGIN_CHANNEL_ID 未設定時は 503
  - JWT の自前検証は避け、LINE の verify endpoint にまかせる (`services/line_id_token.py`)
"""

from __future__ import annotations

import logging

from config import settings
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from services.database import get_session_dep
from services.line_access import ensure_shared_link, is_allowed, report_denied
from services.line_id_token import (
    IdTokenVerifier,
    IdTokenVerifierError,
    get_id_token_verifier,
)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


# 二つの router を module スコープで公開する (main で両方 include する)
liff_page_router = APIRouter(prefix="/liff", tags=["liff"])
liff_api_router = APIRouter(prefix="/api/line", tags=["liff"])


# ---------------------------------------------------------------------------
# LIFF ページ (静的 HTML)
# ---------------------------------------------------------------------------


def _liff_page_html(liff_id: str) -> str:
    """最小の LIFF ページ。LIFF ID 以外はユーザー入力由来を埋め込まないため安全。"""
    # `<` / `>` を含み得るのは liff_id のみ。これは管理者設定の env 値で
    # 英数と hyphen のみ想定だが念のため最低限エスケープする。
    safe_id = (
        liff_id.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&#39;")
    )
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>ライフプランナー LIFF 連携</title>
  <script src="https://static.line-scdn.net/liff/edge/2/sdk.js"></script>
  <style>
    body {{ font-family: system-ui, sans-serif; padding: 2rem; line-height: 1.6; }}
    .ok {{ color: #0a7f2e; }}
    .err {{ color: #b0282c; }}
    code {{ background: #f3f4f6; padding: 0.1rem 0.3rem; border-radius: 3px; }}
  </style>
</head>
<body>
  <h1>ライフプランナー 連携</h1>
  <p id="status">接続中…</p>
  <script>
  (async () => {{
    const status = document.getElementById("status");
    try {{
      await liff.init({{ liffId: "{safe_id}" }});
      if (!liff.isLoggedIn()) {{
        liff.login();
        return;
      }}
      const idToken = liff.getIDToken();
      if (!idToken) {{
        status.innerHTML = '<span class="err">ID token が取得できませんでした。LIFF 設定で "profile" と "openid" スコープを有効にしてください。</span>';
        return;
      }}
      const res = await fetch("/api/line/liff-login", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ id_token: idToken }}),
      }});
      const data = await res.json();
      if (!res.ok) {{
        status.innerHTML = '<span class="err">連携に失敗しました: ' + (data.detail || res.status) + '</span>';
        return;
      }}
      const msg = data.already_linked ? "連携済みです" : "連携しました";
      status.innerHTML = '<span class="ok">' + msg + '</span>: <code>' + data.household_id + '</code>';
    }} catch (err) {{
      status.innerHTML = '<span class="err">エラー: ' + err.message + '</span>';
    }}
  }})();
  </script>
</body>
</html>
"""


@liff_page_router.get("/link.html", response_class=HTMLResponse)
async def liff_link_page() -> HTMLResponse:
    if not settings.line_liff_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LIFF_ID is not configured",
        )
    return HTMLResponse(content=_liff_page_html(settings.line_liff_id))


# ---------------------------------------------------------------------------
# LIFF login API
# ---------------------------------------------------------------------------


class LiffLoginIn(BaseModel):
    id_token: str = Field(..., min_length=10, max_length=4096)


class LiffLoginOut(BaseModel):
    line_user_id: str
    household_id: str
    already_linked: bool  # True = 既に紐付いていた


@liff_api_router.post("/liff-login", response_model=LiffLoginOut)
async def liff_login(
    payload: LiffLoginIn,
    session: AsyncSession = Depends(get_session_dep),
    verifier: IdTokenVerifier = Depends(get_id_token_verifier),
) -> LiffLoginOut:
    if not settings.line_liff_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LIFF is not configured (LIFF_ID missing)",
        )
    if not settings.line_login_channel_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LINE_LOGIN_CHANNEL_ID is not configured",
        )

    try:
        verified = await verifier.verify(
            id_token=payload.id_token,
            client_id=settings.line_login_channel_id,
        )
    except IdTokenVerifierError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"ID token verification failed: {e}",
        ) from e

    line_user_id = verified.sub
    if not line_user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ID token did not include a sub claim",
        )

    if not is_allowed(line_user_id):
        report_denied(line_user_id, check_type="liff_login")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This LINE user is not allowed",
        )

    from instrumentation import emit_business

    link, is_new = await ensure_shared_link(session, line_user_id)
    emit_business(
        domain="line",
        action="liff_login",
        resource_type="household",
        resource_id=link.household_id,
        attributes={"already_linked": not is_new},
        user_id=link.household_id,
    )
    return LiffLoginOut(
        line_user_id=line_user_id,
        household_id=link.household_id,
        already_linked=not is_new,
    )
