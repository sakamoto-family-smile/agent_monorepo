import pytest

pytestmark = pytest.mark.asyncio


async def test_health_returns_ok_with_empty_db(client):
    resp = await client.get("/health")

    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "service": "lifeplanner-agent",
        "db": "ok",
        "last_import_at": None,
        "last_backup_at": None,
    }


async def test_health_shows_last_import_and_backup(client):
    from datetime import date

    from services import backup

    from tests.fixtures.build_sample_csv import build_csv

    r = await client.post(
        "/api/upload", files={"file": ("mf.csv", build_csv(), "text/csv")}
    )
    assert r.status_code in (200, 201), r.text
    backup.run_backup(date(2026, 12, 25))

    data = (await client.get("/health")).json()
    assert data["last_import_at"] is not None
    assert data["last_backup_at"] is not None


async def test_health_returns_503_when_db_is_down(client, monkeypatch):
    from services import database

    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr(database, "session_scope", broken)
    resp = await client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "error"
