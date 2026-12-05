"""LIFF のフォームと API (認証・登録・編集・削除・復元・重複)。SQLite と Postgres の両方で流す。"""
from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa

from app.db.tables import entry_history

from conftest import HUSBAND, LIFF_ID, LOGIN_CHANNEL_ID, WIFE, Env, add, auth

BODY: dict[str, Any] = {
    "name": "山田 太郎",
    "kana": "ヤマダ タロウ",
    "postal_code": "1000001",
    "address1": "東京都千代田区千代田1-2-3",
    "address2": "メゾン 101",
    "relation": "親戚",
    "side": "夫側",
    "note": "連名: 花子",
}


# ── フォームの HTML ───────────────────────────────────────────────────────


async def test_form_page_embeds_liff_id_with_csp(env: Env) -> None:
    res = await env.client.get("/liff/form.html")
    assert res.status_code == 200
    html = res.text
    assert f'const LIFF_ID = "{LIFF_ID}";' in html
    assert "{{" not in html
    csp = res.headers["content-security-policy"]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert f'nonce="{nonce}"' in html
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert res.headers["cache-control"] == "no-store"


async def test_form_page_escapes_liff_id(env: Env) -> None:
    env.set_settings(liff_id='x"</script><script>alert(1)</script>')
    html = (await env.client.get("/liff/form.html")).text
    assert "</script><script>alert(1)" not in html
    assert "\\u003c/script>" in html


async def test_form_and_api_are_503_without_liff(env: Env) -> None:
    env.set_settings(liff_id="")
    assert (await env.client.get("/liff/form.html")).status_code == 503
    assert (await env.client.get("/api/liff/options", headers=auth())).status_code == 503


# ── 認証 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, 401),
        ({"Authorization": "token-husband"}, 401),
        ({"Authorization": "Bearer "}, 401),
        (auth("forged"), 401),
        (auth("token-stranger"), 403),
        (auth("token-wife"), 200),
    ],
)
async def test_auth(env: Env, headers: dict[str, str], expected: int) -> None:
    res = await env.client.get("/api/liff/options", headers=headers)
    assert res.status_code == expected


async def test_auth_uses_login_channel_id(env: Env) -> None:
    await env.client.get("/api/liff/options", headers=auth())
    assert env.verifier.calls == [("token-husband", LOGIN_CHANNEL_ID)]


async def test_options(env: Env) -> None:
    data = (await env.client.get("/api/liff/options", headers=auth())).json()
    assert "親戚" in data["relations"]
    assert data["sides"] == ["夫側", "妻側", "共通"]


# ── 登録 ──────────────────────────────────────────────────────────────────


async def test_create_normalizes_and_records_user_from_token(env: Env) -> None:
    # フォームから created_by を送っても無視され、トークンの userId が記録される
    res = await env.client.post("/api/liff/entries", json={**BODY, "created_by": "Uevil"}, headers=auth("token-wife"))
    assert res.status_code == 201
    entry = res.json()["entry"]
    assert entry["kana"] == "やまだ たろう"
    assert entry["postal_code"] == "100-0001"
    assert entry["version"] == 1
    assert entry["updated_by"] == "妻"
    with env.engine.connect() as conn:
        assert conn.execute(sa.select(entry_history.c.changed_by)).scalar_one() == WIFE


async def test_create_rejects_invalid_input(env: Env) -> None:
    res = await env.client.post("/api/liff/entries", json={**BODY, "relation": "いとこ"}, headers=auth())
    assert res.status_code == 422
    assert res.json()["error"] == "invalid"
    assert "間柄" in res.json()["message"]


async def test_create_rejects_oversized_field(env: Env) -> None:
    res = await env.client.post("/api/liff/entries", json={**BODY, "note": "x" * 3000}, headers=auth())
    assert res.status_code == 422


async def test_create_exact_duplicate_needs_confirmation(env: Env) -> None:
    existing = add(env.engine, name="山田太郎", address1="東京都千代田区千代田一丁目2番3号", postal_code=None)
    res = await env.client.post("/api/liff/entries", json=BODY, headers=auth())
    assert res.status_code == 409
    data = res.json()
    assert data["error"] == "duplicate"
    assert [d["id"] for d in data["duplicates"]] == [existing.id]
    assert data["duplicates"][0]["level"] == "exact"
    assert data["duplicates"][0]["label"] == "同じ人"
    res = await env.client.post("/api/liff/entries", json={**BODY, "confirm_duplicate": True}, headers=auth())
    assert res.status_code == 201


async def test_create_with_suspect_or_info_does_not_block(env: Env) -> None:
    add(env.engine, name="山田 太郎", postal_code="530-0001", address1="大阪府大阪市北区梅田1-1")  # 同じ名前・別住所
    add(env.engine, name="山田 花子", kana="やまだ はなこ", address1="東京都千代田区千代田1-2-3")  # 同じ住所
    res = await env.client.post("/api/liff/entries", json=BODY, headers=auth())
    assert res.status_code == 201


async def test_create_matching_deleted_entry_does_not_block(env: Env) -> None:
    old = (await env.client.post("/api/liff/entries", json=BODY, headers=auth())).json()["entry"]
    await env.client.delete(f"/api/liff/entries/{old['id']}?version=1", headers=auth())
    check = await env.client.post("/api/liff/entries/check", json=BODY, headers=auth())
    dup = check.json()["duplicates"][0]
    assert dup["id"] == old["id"]
    assert dup["deleted"] is True
    res = await env.client.post("/api/liff/entries", json=BODY, headers=auth())
    assert res.status_code == 201


# ── 重複の確認 (保存前) ───────────────────────────────────────────────────


async def test_check_returns_all_levels_and_excludes_self(env: Env) -> None:
    me = add(env.engine, name="山田 太郎", address1="東京都千代田区千代田1-2-3", postal_code="100-0001")
    family = add(env.engine, name="山田 花子", kana="やまだ はなこ", address1="東京都千代田区千代田1-2-3")
    res = await env.client.post("/api/liff/entries/check", json={**BODY, "id": me.id}, headers=auth())
    assert [(d["id"], d["level"]) for d in res.json()["duplicates"]] == [(family.id, "info")]
    res = await env.client.post("/api/liff/entries/check", json=BODY, headers=auth())
    assert [(d["id"], d["level"]) for d in res.json()["duplicates"]] == [(me.id, "exact"), (family.id, "info")]


async def test_check_reports_invalid_input(env: Env) -> None:
    res = await env.client.post("/api/liff/entries/check", json={**BODY, "postal_code": "12"}, headers=auth())
    assert res.status_code == 422


# ── 編集・削除・復元 ──────────────────────────────────────────────────────


async def _create(env: Env, **overrides: Any) -> dict[str, Any]:
    res = await env.client.post("/api/liff/entries", json={**BODY, **overrides}, headers=auth())
    assert res.status_code == 201, res.text
    return res.json()["entry"]


async def test_get_and_update(env: Env) -> None:
    entry = await _create(env)
    got = (await env.client.get(f"/api/liff/entries/{entry['id']}", headers=auth("token-wife"))).json()["entry"]
    assert got["address2"] == "メゾン 101"
    res = await env.client.put(
        f"/api/liff/entries/{entry['id']}",
        json={**BODY, "address1": "東京都千代田区千代田9-9", "version": got["version"]},
        headers=auth("token-wife"),
    )
    assert res.status_code == 200
    updated = res.json()["entry"]
    assert updated["version"] == 2
    assert updated["updated_by"] == "妻"


async def test_update_with_stale_version_conflicts(env: Env) -> None:
    entry = await _create(env)
    url = f"/api/liff/entries/{entry['id']}"
    first = await env.client.put(url, json={**BODY, "note": "妻", "version": 1}, headers=auth("token-wife"))
    assert first.status_code == 200
    second = await env.client.put(url, json={**BODY, "note": "夫", "version": 1}, headers=auth())
    assert second.status_code == 409
    assert second.json()["error"] == "conflict"
    current = (await env.client.get(url, headers=auth())).json()["entry"]
    assert current["note"] == "妻"


async def test_update_into_duplicate_of_other_needs_confirmation(env: Env) -> None:
    other = await _create(env)
    entry = await _create(env, name="佐藤 花子", kana="さとう はなこ", postal_code="530-0001", address1="大阪府")
    url = f"/api/liff/entries/{entry['id']}"
    res = await env.client.put(url, json={**BODY, "version": 1}, headers=auth())
    assert res.status_code == 409
    assert res.json()["duplicates"][0]["id"] == other["id"]
    res = await env.client.put(url, json={**BODY, "version": 1, "confirm_duplicate": True}, headers=auth())
    assert res.status_code == 200


async def test_update_requires_version(env: Env) -> None:
    entry = await _create(env)
    res = await env.client.put(f"/api/liff/entries/{entry['id']}", json=BODY, headers=auth())
    assert res.status_code == 422


async def test_delete_then_restore(env: Env) -> None:
    entry = await _create(env)
    url = f"/api/liff/entries/{entry['id']}"
    assert (await env.client.delete(url + "?version=9", headers=auth())).status_code == 409
    assert (await env.client.delete(url + "?version=1", headers=auth())).status_code == 200
    assert (await env.client.get(url, headers=auth())).status_code == 404
    assert (await env.client.delete(url + "?version=2", headers=auth())).status_code == 404
    res = await env.client.post(url + "/restore", headers=auth("token-wife"))
    assert res.status_code == 200
    assert res.json()["entry"]["version"] == 3
    assert (await env.client.post(url + "/restore", headers=auth())).status_code == 404


async def test_missing_entry(env: Env) -> None:
    assert (await env.client.get("/api/liff/entries/999", headers=auth())).status_code == 404
    res = await env.client.put("/api/liff/entries/999", json={**BODY, "version": 1}, headers=auth())
    assert res.status_code == 404


async def test_api_requires_auth_for_writes(env: Env) -> None:
    entry = add(env.engine)
    for method, url in (
        ("POST", "/api/liff/entries"),
        ("PUT", f"/api/liff/entries/{entry.id}"),
        ("DELETE", f"/api/liff/entries/{entry.id}?version=1"),
        ("POST", f"/api/liff/entries/{entry.id}/restore"),
        ("GET", f"/api/liff/entries/{entry.id}"),
        ("POST", "/api/liff/entries/check"),
    ):
        res = await env.client.request(method, url, json={**BODY, "version": 1}, headers=auth("token-stranger"))
        assert res.status_code == 403, (method, url)


async def test_api_does_not_log_personal_data(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.INFO):
        entry = await _create(env)
        await env.client.put(f"/api/liff/entries/{entry['id']}", json={**BODY, "version": 1}, headers=auth())
    assert "山田" not in caplog.text
    assert "千代田" not in caplog.text
    assert HUSBAND not in caplog.text
