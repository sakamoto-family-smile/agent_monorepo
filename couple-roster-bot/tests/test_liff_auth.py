"""LINE の verify API の呼び出し (httpx の MockTransport で偽の LINE を立てる)。"""
from __future__ import annotations

import httpx
import pytest

from app.liff.auth import LINE_VERIFY_URL, IdTokenError, LineIdTokenVerifier


def _verifier(handler) -> LineIdTokenVerifier:
    return LineIdTokenVerifier(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_verify_ok_sends_token_and_client_id() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"sub": "U" + "a" * 32, "aud": "123", "iss": "https://access.line.me"})

    v = _verifier(handler)
    user = await v.verify("tok", "123")
    await v.close()
    assert user.user_id == "U" + "a" * 32
    assert str(seen[0].url) == LINE_VERIFY_URL
    assert seen[0].content == b"id_token=tok&client_id=123"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error": "invalid_request", "error_description": "IdToken expired."}),
        httpx.Response(200, json={"aud": "123"}),
        httpx.Response(200, content=b"not json"),
    ],
)
async def test_verify_rejects(response: httpx.Response) -> None:
    v = _verifier(lambda _req: response)
    with pytest.raises(IdTokenError):
        await v.verify("tok", "123")


async def test_verify_rejects_empty_and_network_error() -> None:
    def boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    v = _verifier(boom)
    with pytest.raises(IdTokenError):
        await v.verify("", "123")
    with pytest.raises(IdTokenError):
        await v.verify("tok", "")
    with pytest.raises(IdTokenError, match="network"):
        await v.verify("tok", "123")
