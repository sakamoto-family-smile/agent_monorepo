"""LINE Messaging API の呼び出し。応答は reply で返す (push の無料通数を使わない。PROPOSAL-0021 §3.3)。

push は写真の読み取りの結果 (時間がかかり reply が使えない) だけに使う。

テストは ``LineApi`` を満たす偽物を create_app に渡す。
"""
from __future__ import annotations

from typing import Any, Protocol

import httpx

API_BASE = "https://api.line.me"
DATA_API_BASE = "https://api-data.line.me"
TIMEOUT = httpx.Timeout(10.0)
# 1 回の reply で送れるメッセージは 5 件まで
MAX_MESSAGES = 5


class LineApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"LINE API {status}: {detail}")
        self.status = status


class LineApi(Protocol):
    async def reply(self, reply_token: str, messages: list[dict[str, Any]]) -> None: ...

    async def push(self, to: str, messages: list[dict[str, Any]]) -> None: ...

    async def get_content(self, message_id: str, max_bytes: int) -> bytes: ...


class ContentTooLarge(Exception):
    pass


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

    async def push(self, to: str, messages: list[dict[str, Any]]) -> None:
        res = await self._client.post(
            f"{API_BASE}/v2/bot/message/push",
            json={"to": to, "messages": messages[:MAX_MESSAGES]},
            headers=self._headers,
        )
        if res.status_code >= 400:
            raise LineApiError(res.status_code, res.text[:200])

    async def get_content(self, message_id: str, max_bytes: int) -> bytes:
        """送られた写真の中身。max_bytes を超えたら途中でやめて ContentTooLarge。"""
        url = f"{DATA_API_BASE}/v2/bot/message/{message_id}/content"
        async with self._client.stream("GET", url, headers=self._headers) as res:
            if res.status_code >= 400:
                await res.aread()
                raise LineApiError(res.status_code, res.text[:200])
            chunks: list[bytes] = []
            size = 0
            async for chunk in res.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise ContentTooLarge(message_id)
                chunks.append(chunk)
        return b"".join(chunks)
