"""LIFF 連携 (/liff/link.html, /api/line/liff-login) の統合テスト。

ID トークン検証は LINE の API を叩かず、`StubIdTokenVerifier` を差し替えて行う。
"""

from __future__ import annotations

import time

import pytest
from services.line_id_token import (
    IdTokenVerifier,
    IdTokenVerifierError,
    VerifiedIdToken,
    set_id_token_verifier,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Stub verifier
# ---------------------------------------------------------------------------


class StubIdTokenVerifier:
    def __init__(
        self,
        *,
        sub: str = "U_stub_line_user",
        fail: bool = False,
    ) -> None:
        self.sub = sub
        self.fail = fail
        self.called_with: dict = {}

    async def verify(self, *, id_token: str, client_id: str) -> VerifiedIdToken:
        self.called_with = {"id_token": id_token, "client_id": client_id}
        if self.fail:
            raise IdTokenVerifierError("stub: bad token")
        return VerifiedIdToken(
            sub=self.sub,
            name=None,
            email=None,
            aud=client_id,
            iss="https://access.line.me",
            exp=int(time.time()) + 3600,
        )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def liff_env(client, monkeypatch):
    """LIFF_ID / LINE_LOGIN_CHANNEL_ID を有効にした client + スタブ verifier。

    `client` fixture が config を reload する一方で、ルート (`routes.line_liff`) は
    sys.modules キャッシュから再ロードされないため、ルート側が握る settings
    インスタンス (= `routes.line_liff.settings`) に対して直接属性を差し替える。
    """
    from routes import line_liff as liff_route

    monkeypatch.setattr(liff_route.settings, "line_liff_id", "1234567890-abcdefgh")
    monkeypatch.setattr(
        liff_route.settings, "line_login_channel_id", "1234567890"
    )

    verifier: IdTokenVerifier = StubIdTokenVerifier()
    set_id_token_verifier(verifier)
    yield client, verifier
    set_id_token_verifier(None)


# ---------------------------------------------------------------------------
# LIFF HTML page
# ---------------------------------------------------------------------------


async def test_liff_page_returns_503_when_liff_id_missing(client):
    from config import settings

    # 既定値は空文字 (未設定)
    assert settings.line_liff_id == ""
    r = await client.get("/liff/link.html")
    assert r.status_code == 503


async def test_liff_page_renders_html_with_liff_id(liff_env):
    c, _ = liff_env
    r = await c.get("/liff/link.html")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    body = r.text
    assert "liff.init" in body
    assert "1234567890-abcdefgh" in body
    # SDK 読み込み
    assert "static.line-scdn.net/liff/edge/2/sdk.js" in body


async def test_liff_page_escapes_dangerous_chars_in_liff_id(client, monkeypatch):
    from routes import line_liff as liff_route

    monkeypatch.setattr(
        liff_route.settings, "line_liff_id", '"><script>alert(1)</script>'
    )
    r = await client.get("/liff/link.html")
    assert r.status_code == 200
    # 生のスクリプトタグは出てはいけない (<script>alert のペイロード)
    assert "<script>alert(1)</script>" not in r.text
    # エスケープ済みのエンティティは含まれるはず
    assert "&lt;script&gt;" in r.text


# ---------------------------------------------------------------------------
# /api/line/liff-login
# ---------------------------------------------------------------------------


async def test_liff_login_returns_503_when_liff_id_missing(client):
    r = await client.post("/api/line/liff-login", json={"id_token": "x" * 30})
    assert r.status_code == 503


async def test_liff_login_returns_503_when_login_channel_missing(client, monkeypatch):
    from routes import line_liff as liff_route

    monkeypatch.setattr(liff_route.settings, "line_liff_id", "some-liff")
    # line_login_channel_id は設定しない
    r = await client.post("/api/line/liff-login", json={"id_token": "x" * 30})
    assert r.status_code == 503


async def test_liff_login_returns_401_when_verifier_raises(client, monkeypatch):
    from routes import line_liff as liff_route

    monkeypatch.setattr(liff_route.settings, "line_liff_id", "some-liff")
    monkeypatch.setattr(liff_route.settings, "line_login_channel_id", "1234567890")
    set_id_token_verifier(StubIdTokenVerifier(fail=True))
    try:
        r = await client.post("/api/line/liff-login", json={"id_token": "x" * 30})
        assert r.status_code == 401
        assert "ID token verification failed" in r.json()["detail"]
    finally:
        set_id_token_verifier(None)


async def test_liff_login_links_to_shared_household(liff_env):
    c, verifier = liff_env
    r = await c.post("/api/line/liff-login", json={"id_token": "dummy-token-xxxxx"})
    assert r.status_code == 200
    assert r.json() == {
        "line_user_id": "U_stub_line_user",
        "household_id": "test-household",
        "already_linked": False,
    }
    # verifier に正しい client_id が渡ったこと
    assert verifier.called_with["client_id"] == "1234567890"


async def test_liff_login_cannot_choose_household(liff_env):
    c, _ = liff_env
    r = await c.post(
        "/api/line/liff-login",
        json={"id_token": "dummy-token-xxxxx", "household_id": "other-household"},
    )
    assert r.status_code == 200
    assert r.json()["household_id"] == "test-household"


async def test_liff_login_is_idempotent(liff_env):
    c, _ = liff_env
    await c.post("/api/line/liff-login", json={"id_token": "t" * 30})
    r = await c.post("/api/line/liff-login", json={"id_token": "t" * 30})
    assert r.status_code == 200
    assert r.json()["already_linked"] is True


async def test_liff_login_403_when_not_allowed(liff_env):
    c, verifier = liff_env
    verifier.sub = "U_stranger"
    r = await c.post("/api/line/liff-login", json={"id_token": "t" * 30})
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# LineIdTokenVerifier (low-level, network stubbed)
# ---------------------------------------------------------------------------


async def test_line_id_token_verifier_parses_ok_response(monkeypatch):
    """LINE の verify endpoint が 200 で JSON を返したら VerifiedIdToken を生成できる。"""
    import httpx
    from services.line_id_token import LineIdTokenVerifier

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/oauth2/v2.1/verify"
        assert request.method == "POST"
        return httpx.Response(
            200,
            json={
                "iss": "https://access.line.me",
                "sub": "Uline123",
                "aud": "1234567890",
                "exp": int(time.time()) + 3600,
                "name": "テスト太郎",
                "email": "test@example.com",
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://api.line.me"
    ) as http:
        verifier = LineIdTokenVerifier(http_client=http)
        # MockTransport は base_url で解決するので、呼出 URL を差し替える必要あり
        monkeypatch.setattr(
            "services.line_id_token.LINE_VERIFY_URL",
            "https://api.line.me/oauth2/v2.1/verify",
        )
        result = await verifier.verify(id_token="token", client_id="1234567890")

    assert result.sub == "Uline123"
    assert result.aud == "1234567890"


async def test_line_id_token_verifier_raises_on_400():
    import httpx
    from services.line_id_token import LineIdTokenVerifier

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_request", "error_description": "expired"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        verifier = LineIdTokenVerifier(http_client=http)
        with pytest.raises(IdTokenVerifierError) as exc:
            await verifier.verify(id_token="bad", client_id="1234567890")

    assert "HTTP 400" in str(exc.value)


async def test_line_id_token_verifier_rejects_empty_inputs():
    from services.line_id_token import LineIdTokenVerifier

    verifier = LineIdTokenVerifier()
    with pytest.raises(IdTokenVerifierError):
        await verifier.verify(id_token="", client_id="x")
    with pytest.raises(IdTokenVerifierError):
        await verifier.verify(id_token="abc", client_id="")
