"""Tailscale 限定のページの土台: 見てよい人の確認、ヘッダ、ページの登録、受け口。"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import httpx
import pytest
from private_web import Page, create_private_app, serve

ROOT = Path(__file__).parent.parent
ALICE = {"Tailscale-User-Login": "Alice@example.com"}


async def _load() -> dict:
    return {"secret": 42}


def _page(tmp_path) -> Page:
    (tmp_path / "index.html").write_text("<h1>page</h1>")
    return Page(name="demo", directory=tmp_path, load=_load)


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://web.test")


@pytest.fixture
async def web(tmp_path):
    app = create_private_app((_page(tmp_path),), allowed_users=frozenset({"alice@example.com"}))
    async with _client(app) as client:
        yield client


async def test_allowed_user_sees_the_page_and_its_data(web):
    assert "page" in (await web.get("/demo/", headers=ALICE)).text
    assert (await web.get("/demo/data", headers=ALICE)).json() == {"secret": 42}
    assert (await web.get("/static/ui.js", headers=ALICE)).status_code == 200


@pytest.mark.parametrize("path", ["/", "/demo/", "/demo/data", "/static/ui.js", "/none"])
@pytest.mark.parametrize(
    "headers",
    [
        [],
        [("Tailscale-User-Login", "")],
        [("Tailscale-User-Login", "mallory@example.com")],
        [("Tailscale-User-Login", "alice@example.com"), ("Tailscale-User-Login", "mallory@example.com")],
    ],
)
async def test_everyone_else_is_refused(web, path, headers):
    response = await web.get(path, headers=headers)
    assert response.status_code == 403
    assert "42" not in response.text


@pytest.mark.parametrize("login", ["alice@example.com", ""])
async def test_nobody_is_allowed_by_default(tmp_path, login):
    async with _client(create_private_app((_page(tmp_path),), allowed_users=frozenset())) as client:
        assert (await client.get("/demo/", headers={"Tailscale-User-Login": login})).status_code == 403


async def test_redirects_stay_on_the_same_origin(web):
    for path in ("/", "/demo"):
        response = await web.get(path, headers=ALICE)
        assert (response.status_code, response.headers["location"]) == (307, "/demo/")


async def test_every_response_has_the_security_headers(web):
    for path, headers in (("/demo/", ALICE), ("/demo/data", ALICE), ("/none", ALICE), ("/", {})):
        response = await web.get(path, headers=headers)
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert "unsafe" not in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"


async def test_pages_are_read_only_and_do_not_leak_files(web):
    assert (await web.post("/demo/data", headers=ALICE)).status_code == 405
    for path in ("/demo/../secret", "/demo/%2e%2e/secret", "/static/%2e%2e/gate.py", "/api/transactions", "/docs"):
        assert (await web.get(path, headers=ALICE)).status_code == 404


async def test_serve_listens_on_its_own_port_and_stops(tmp_path):
    app = create_private_app((_page(tmp_path),), allowed_users=frozenset({"alice@example.com"}))
    async with httpx.AsyncClient() as client:
        async with serve(app, port=0) as port:
            url = f"http://127.0.0.1:{port}/demo/data"
            assert (await client.get(url, headers=ALICE)).json() == {"secret": 42}
            assert (await client.get(url)).status_code == 403
        with pytest.raises(httpx.ConnectError):
            await client.get(url)


async def test_serve_fails_loudly_when_the_port_is_taken(tmp_path):
    app = create_private_app((_page(tmp_path),), allowed_users=frozenset())
    async with serve(app, port=0) as port:
        with pytest.raises(OSError):
            async with serve(app, port=port):
                pass


def test_private_web_does_not_depend_on_this_agent():
    """共通パッケージに移せるよう、このエージェントのコードを読み込まない。"""
    allowed = {"private_web", "starlette", "uvicorn", *sys.stdlib_module_names}
    for path in (ROOT / "app/private_web").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            names += [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert {n.split(".")[0] for n in names} <= allowed, path.name


# ---- 常駐の設定 ----


def test_pages_are_served_only_inside_the_tailnet():
    serve_config = json.loads((ROOT / "config/tailscale-serve.json").read_text())
    assert serve_config["AllowFunnel"] == {"${TS_CERT_DOMAIN}:443": True}
    assert list(serve_config["Web"]["${TS_CERT_DOMAIN}:443"]["Handlers"]) == ["/api/line/webhook"]
    assert serve_config["Web"]["${TS_CERT_DOMAIN}:8443"]["Handlers"] == {"/": {"Proxy": "http://backend:8081"}}


def test_page_port_is_not_published_to_the_host():
    compose = (ROOT / "docker-compose.local.yml").read_text()
    published = [line.strip() for line in compose.splitlines() if line.strip().startswith('- "127.0.0.1')]
    assert published == ['- "127.0.0.1:${LIFEPLANNER_LOCAL_PORT:-8004}:8080"']
    assert compose.count("ports:") == 1
    assert "WEB_PORT: 8081" in compose
