"""DNS リバインディング対策 (Host の確認)。"""

from __future__ import annotations

import pytest
from config import parse_allowed_hosts


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/summary", "/api/transactions", "/health", "/api/line/webhook/x"])
@pytest.mark.parametrize("host", ["evil.example", "evil.example:8004", "localhost.evil.example", "", "[bad"])
async def test_other_hosts_are_refused(client, path, host):
    r = await client.get(path, headers={"Host": host, "X-Household-ID": "test-household"})
    assert r.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["localhost:8004", "127.0.0.1:8004", "LOCALHOST"])
async def test_local_hosts_are_served(client, host):
    assert (await client.get("/health", headers={"Host": host})).status_code == 200


@pytest.mark.asyncio
async def test_webhook_is_reachable_on_the_public_host(client):
    r = await client.post(
        "/api/line/webhook", content=b"{}", headers={"Host": "lifeplanner.example.ts.net"}
    )
    assert r.status_code in (401, 503)  # 宛名では断らず、署名と設定の確認まで進む


def test_extra_hosts_are_added_to_the_local_ones():
    assert parse_allowed_hosts("") == {"localhost", "127.0.0.1"}
    assert parse_allowed_hosts(" Dev.ngrok.app , ") == {"localhost", "127.0.0.1", "dev.ngrok.app"}


@pytest.mark.asyncio
async def test_closed_api_leaves_only_the_webhook_and_health(client, monkeypatch):
    # 同じ Mac のほかのコンテナは、Host を localhost と名乗って届く
    monkeypatch.setattr("services.host_guard.config.settings.household_api_enabled", False)
    headers = {"Host": "localhost", "X-Household-ID": "test-household"}
    for path in ("/api/transactions", "/api/summary", "/liff", "/health/x"):
        assert (await client.get(path, headers=headers)).status_code == 403
    assert (await client.get("/health", headers=headers)).status_code == 200
    assert (await client.post("/api/line/webhook", content=b"{}")).status_code in (401, 503)
