"""見てよい人かを確かめ、ブラウザの守りのヘッダを付ける。

本人の確認は、Tailscale の serve が付けるヘッダ (外から来た同じ名前のヘッダは Tailscale が消す) だけで行う。
serve を通らずに届く経路があるとヘッダを偽れるので、このアプリのポートはホストに出さないこと。
"""

from __future__ import annotations

import logging

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

USER_HEADER = "Tailscale-User-Login"

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def is_allowed(headers: Headers, allowed_users: frozenset[str]) -> bool:
    logins = headers.getlist(USER_HEADER)
    return len(logins) == 1 and logins[0].strip().lower() in allowed_users


class TailscaleGate:
    """一番外側に置く。allowed_users は小文字のログイン名で、空なら全員を断る。"""

    def __init__(self, app: ASGIApp, *, allowed_users: frozenset[str]) -> None:
        self._app = app
        self._allowed_users = allowed_users

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return  # WebSocket などは使わない

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(SECURITY_HEADERS)
            await send(message)

        headers = Headers(scope=scope)
        if is_allowed(headers, self._allowed_users):
            await self._app(scope, receive, send_with_headers)
            return
        logger.warning("web page refused (tailscale user header: %s)", USER_HEADER in headers)
        refused = PlainTextResponse("このページを見る権限がありません。", status_code=403)
        await refused(scope, receive, send_with_headers)
