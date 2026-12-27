"""127.0.0.1 だけで待ち受ける HTTP サーバー。外には tailscale serve が tailnet の中にだけ出す。

同じ Mac のコンテナからも 127.0.0.1 には届き、ヘッダも偽れるので、URL の長い乱数でも守る。
"""

from __future__ import annotations

import hmac
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs

from .page import render_done, render_form
from .session import FormSession, Result

MAX_BODY_BYTES = 8 * 1024
REQUEST_TIMEOUT_SECONDS = 15
USER_HEADER = "Tailscale-User-Login"


class FormServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, session: FormSession, *, owner: str, ttl_seconds: int, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.session = session
        self.owner = owner
        self.path_token = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + ttl_seconds
        self.is_done = False

    @property
    def path(self) -> str:
        return f"/{self.path_token}"

    def seconds_left(self) -> int:
        return max(0, int(self.deadline - time.monotonic()))

    def handle_error(self, request, client_address) -> None:
        """既定ではスタックトレースを出す。値が混ざらないよう、起きたことだけを出す。"""
        print("リクエストの処理でエラーが起きました", flush=True)


class _Handler(BaseHTTPRequestHandler):
    server: FormServer
    timeout = REQUEST_TIMEOUT_SECONDS

    def log_message(self, *args) -> None:
        """URL に乱数が入るので、アクセスログは出さない。"""

    def version_string(self) -> str:
        return "secret-form"

    def do_GET(self) -> None:
        if self._is_allowed():
            self._send_form(Result())

    def do_POST(self) -> None:
        if not self._is_allowed():
            return
        data = self._read_form()
        if data is None:
            self._send(400, "送られた内容を読めませんでした")
            return
        result = self.server.session.submit(data)
        saved = ", ".join(sorted(result.messages)) or "なし"
        print(f"保存した項目: {saved} / 形や確認で止めた項目: {len(result.errors)}", flush=True)
        if self.server.session.is_complete() and not result.errors:
            nonce = secrets.token_urlsafe(16)
            self._send(200, render_done(self.server.session, result, nonce), nonce)
            self.server.is_done = True
            return
        self._send_form(result)

    def _is_allowed(self) -> bool:
        is_owner = hmac.compare_digest(
            self.headers.get(USER_HEADER, "").encode(), self.server.owner.encode()
        )
        has_token = hmac.compare_digest(self.path.encode(), self.server.path.encode())
        if is_owner and has_token and self.server.seconds_left() and not self.server.is_done:
            return True
        self._send(404, "見つかりません")
        return False

    def _read_form(self) -> Optional[dict[str, str]]:
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return None
        try:
            parsed = parse_qs(self.rfile.read(int(length)).decode("utf-8"), max_num_fields=20)
        except ValueError:
            return None
        return {name: values[0] for name, values in parsed.items()}

    def _send_form(self, result: Result) -> None:
        nonce = secrets.token_urlsafe(16)
        page = render_form(self.server.session, result, self.server.seconds_left(), nonce)
        self._send(200, page, nonce)

    def _send(self, status: int, html: str, nonce: str = "") -> None:
        body = html.encode("utf-8")
        source = f"'nonce-{nonce}'" if nonce else "'none'"
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; style-src {source}; script-src {source}; form-action 'self';"
            " base-uri 'none'; frame-ancestors 'none'",
        )
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
