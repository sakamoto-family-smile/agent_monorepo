"""LINE Messaging API の呼び出し。応答はすべて reply で返す (push の無料通数を使わない。PROPOSAL-0021 §3.3)。

テストは ``LineApi`` を満たす偽物を create_app に渡す。
"""
from __future__ import annotations

from typing import Any, Protocol

import httpx

API_BASE = "https://api.line.me"
TIMEOUT = httpx.Timeout(10.0)
# 1 回の reply で送れるメッセージは 5 件まで
MAX_MESSAGES = 5


class LineApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"LINE API {status}: {detail}")
        self.status = status


class LineApi(Protocol):
    async def reply(self, reply_token: str, messages: list[dict[str, Any]]) -> None: ...


class HttpLineApi:
    def __init__(self, access_token: str, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=TIMEOUT)
        self._headers = {"Authorization": f"Bearer {access_token}"}

    async def close(self) -> None:
        await self._client.aclose()

    async def reply(self, reply_token: str, messages: list[dict[str, Any]]) -> None:
        res = await self._client.post(
            f"{API_BASE}/v2/bot/message/reply",
            json={"replyToken": reply_token, "messages": messages[:MAX_MESSAGES]},
            headers=self._headers,
        )
        if res.status_code >= 400:
            raise LineApiError(res.status_code, res.text[:200])
