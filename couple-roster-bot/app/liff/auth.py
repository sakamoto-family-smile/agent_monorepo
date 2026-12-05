"""LIFF の ID トークンの検証 (lifeplanner-agent の services/line_id_token.py と同じ考え方)。

JWT を自前で検証せず、LINE の `POST /oauth2/v2.1/verify` に任せる。
トークンの宛先 (aud) が自分の LINE ログインチャンネルか・期限内かは LINE が確かめる。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx

LINE_VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"
TIMEOUT = httpx.Timeout(10.0)


class IdTokenError(Exception):
    """ID トークンが無効 (期限切れ・宛先違い・改ざん) か、検証できなかった。"""


@dataclass(frozen=True)
class VerifiedUser:
    user_id: str


class IdTokenVerifier(Protocol):
    async def verify(self, id_token: str, client_id: str) -> VerifiedUser: ...


class LineIdTokenVerifier:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=TIMEOUT)

    async def close(self) -> None:
        await self._client.aclose()

    async def verify(self, id_token: str, client_id: str) -> VerifiedUser:
        if not id_token or not client_id:
            raise IdTokenError("missing token or client id")
        try:
            res = await self._client.post(LINE_VERIFY_URL, data={"id_token": id_token, "client_id": client_id})
        except httpx.HTTPError as e:
            raise IdTokenError("network error") from e
        if res.status_code != 200:
            # 本文には理由 (期限切れなど) が入るが、トークンの中身は含まないので先頭だけ残す
            raise IdTokenError(f"verify failed: HTTP {res.status_code} {res.text[:100]}")
        try:
            sub = res.json().get("sub")
        except ValueError as e:
            raise IdTokenError("non-JSON response") from e
        if not sub:
            raise IdTokenError("missing sub")
        return VerifiedUser(user_id=str(sub))
