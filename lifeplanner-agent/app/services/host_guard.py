"""家計の API を、手元の宛名 (localhost など) で来たリクエストにだけ開く (PROPOSAL-0022)。

API には認証が無く、127.0.0.1 にしか出していない。それでも、悪意のあるページが自分のドメインの
向き先を 127.0.0.1 に変える (DNS リバインディング) と、ブラウザ経由で読めてしまう。
そのとき Host ヘッダには相手のドメインが入るので、Host で見分けて断る。

Host は名乗るだけなので、同じ Mac で動くほかのコンテナ (host.docker.internal 経由で 127.0.0.1 に届く) は
見分けられない。常駐させるときは HOUSEHOLD_API_ENABLED=false にして、API そのものを閉じる。
"""

from __future__ import annotations

from urllib.parse import urlsplit

import config
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# Funnel の公開ホスト名で届く。署名で守られているので、宛名は問わない
_PUBLIC_PATHS = frozenset({"/api/line/webhook"})
# API を閉じても、手元の宛名には答える (死活確認)
_HEALTH_PATH = "/health"


def _hostname(scope: Scope) -> str:
    raw = next((v for k, v in scope["headers"] if k == b"host"), b"").decode("latin-1")
    try:
        return urlsplit(f"//{raw}").hostname or ""
    except ValueError:
        return ""


class HostGuardMiddleware:
    def __init__(self, app: ASGIApp, *, allowed_hosts: frozenset[str]) -> None:
        self._app = app
        self._allowed_hosts = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._is_open(scope):
            await self._app(scope, receive, send)
            return
        response = JSONResponse({"detail": "Not allowed"}, status_code=403)
        await response(scope, receive, send)

    def _is_open(self, scope: Scope) -> bool:
        path = scope["path"]
        if path in _PUBLIC_PATHS:
            return True
        if _hostname(scope) not in self._allowed_hosts:
            return False
        return config.settings.household_api_enabled or path == _HEALTH_PATH
