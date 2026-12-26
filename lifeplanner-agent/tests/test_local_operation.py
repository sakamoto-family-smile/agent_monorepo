"""Mac mini での常駐に使う部分: migration・バックアップ・定期処理・本番の起動。"""

from __future__ import annotations

import importlib
import sqlite3
from datetime import UTC, date, datetime, timedelta

import config
import httpx
import pytest
from models.db import Base, ConversationMessage, Household, ProcessedEvent
from repositories.conversation import add_exchange
from services import backup, database
from services.migrate import upgrade_sqlite
from services.scheduler import Scheduler
from sqlalchemy import create_engine, func, inspect, select

DAY = date(2026, 12, 25)


# ---- migration ----


def test_migrations_create_the_same_tables_as_the_models(tmp_path):
    db = tmp_path / "m.db"
    assert upgrade_sqlite(f"sqlite+aiosqlite:///{db}") is True
    assert upgrade_sqlite(f"sqlite+aiosqlite:///{db}") is True  # 2 回目は何もしない

    inspector = inspect(create_engine(f"sqlite:///{db}"))
    actual = {
        t: {c["name"] for c in inspector.get_columns(t)}
        for t in inspector.get_table_names()
        if t != "alembic_version"
    }
    expected = {t.name: {c.name for c in t.columns} for t in Base.metadata.sorted_tables}
    assert actual == expected


def test_migration_is_skipped_on_postgres():
    assert upgrade_sqlite("postgresql+asyncpg://u:p@h/db") is False


# ---- backup ----


@pytest.fixture
def backup_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "db_url", f"sqlite+aiosqlite:///{tmp_path}/app.db")
    monkeypatch.setattr(config.settings, "backup_dir", "")
    monkeypatch.setattr(config.settings, "backup_keep", 2)
    monkeypatch.setattr(config.settings, "healthcheck_ping_url", "")
    conn = sqlite3.connect(tmp_path / "app.db")
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    conn.close()
    return tmp_path / "backup"


def test_backup_is_readable_and_private(backup_env):
    path = backup.run_backup(DAY)
    assert path == backup_env / "lifeplanner-20261225.db"
    assert sqlite3.connect(path).execute("SELECT x FROM t").fetchone() == (42,)
    assert path.stat().st_mode & 0o077 == 0
    assert backup_env.stat().st_mode & 0o077 == 0
    assert list(backup_env.glob("*.part")) == []


def test_backup_keeps_only_recent_generations(backup_env):
    for i in range(4):
        backup.run_backup(DAY + timedelta(days=i))
    assert [p.name for p in sorted(backup_env.iterdir())] == [
        "lifeplanner-20261227.db",
        "lifeplanner-20261228.db",
    ]


def test_backup_fails_without_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "db_url", f"sqlite+aiosqlite:///{tmp_path}/none.db")
    with pytest.raises(backup.BackupError):
        backup.run_backup(DAY)


def test_backup_refuses_non_sqlite(monkeypatch):
    monkeypatch.setattr(config.settings, "db_url", "postgresql+asyncpg://u:p@h/db")
    monkeypatch.setattr(config.settings, "backup_dir", "")
    with pytest.raises(backup.BackupError):
        backup.run_backup(DAY)


# ---- scheduler ----


class Pings:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        return httpx.Response(200)


def _scheduler(now: list[datetime], pings: Pings | None = None) -> Scheduler:
    return Scheduler(http=pings.http if pings else None, clock=lambda: now[0])


@pytest.fixture
def due_env(client, monkeypatch, tmp_path):
    monkeypatch.setattr(config.settings, "backup_enabled", True)
    monkeypatch.setattr(config.settings, "backup_hour", 3)
    monkeypatch.setattr(config.settings, "backup_dir", str(tmp_path / "backup"))
    return tmp_path / "backup"


@pytest.mark.asyncio
async def test_scheduler_waits_for_the_hour_then_runs_once(due_env, monkeypatch):
    calls: list[date] = []
    original = backup.run_backup
    monkeypatch.setattr(backup, "run_backup", lambda day: (calls.append(day), original(day))[1])
    now = [datetime(2026, 12, 25, 2, 59, tzinfo=UTC)]
    scheduler = _scheduler(now)
    await scheduler.tick()
    assert calls == []

    now[0] = datetime(2026, 12, 25, 3, 0, tzinfo=UTC)
    await scheduler.tick()
    await scheduler.tick()
    await _scheduler(now).tick()  # 再起動しても、その日の分があれば作り直さない
    assert calls == [DAY]


@pytest.mark.asyncio
async def test_scheduler_purges_only_old_processed_events(due_env):
    now = [datetime(2026, 12, 25, 4, 0, tzinfo=UTC)]
    async with database.session_scope() as session:
        session.add(ProcessedEvent(event_id="old", processed_at=now[0] - timedelta(days=8)))
        session.add(ProcessedEvent(event_id="new", processed_at=now[0] - timedelta(days=1)))
        await session.commit()
    await _scheduler(now).tick()
    async with database.session_scope() as session:
        assert list(await session.scalars(select(ProcessedEvent.event_id))) == ["new"]
        assert await session.scalar(select(func.count()).select_from(ProcessedEvent)) == 1


@pytest.mark.asyncio
async def test_scheduler_pings_and_reports_failure_then_recovery(due_env, monkeypatch):
    monkeypatch.setattr(config.settings, "healthcheck_ping_url", "https://hc.example/abc")
    original = backup.run_backup

    def fail(day: date):
        raise backup.BackupError("disk full")

    now = [datetime(2026, 12, 25, 1, 0, tzinfo=UTC)]
    pings = Pings()
    scheduler = _scheduler(now, pings)
    await scheduler.tick()
    now[0] += timedelta(minutes=1)
    await scheduler.tick()  # 5 分たっていないので送らない
    assert pings.urls == ["https://hc.example/abc"]

    monkeypatch.setattr(backup, "run_backup", fail)
    now[0] = datetime(2026, 12, 25, 3, 0, tzinfo=UTC)
    await scheduler.tick()
    monkeypatch.setattr(backup, "run_backup", original)
    now[0] += timedelta(minutes=1)
    await scheduler.tick()
    assert pings.urls[1:] == ["https://hc.example/abc/fail", "https://hc.example/abc"]


# ---- 本番 (APP_ENV=prod) の起動 ----


@pytest.mark.asyncio
async def test_prod_startup_migrates_and_hides_docs(tmp_path, monkeypatch):
    for key, value in {
        "APP_ENV": "prod",
        "DB_URL": f"sqlite+aiosqlite:///{tmp_path}/prod.db",
        "DATA_DIR": str(tmp_path),
        "MF_CSV_DIR": str(tmp_path / "mf_csv"),
        "BACKUP_ENABLED": "true",
        "BACKUP_HOUR": "0",
        "LLM_MOCK_MODE": "true",
    }.items():
        monkeypatch.setenv(key, value)
    import main

    importlib.reload(config)
    importlib.reload(database)
    importlib.reload(main)
    async with main.app.router.lifespan_context(main.app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://localhost"
        ) as c:
            assert (await c.get("/health")).json()["db"] == "ok"
            for path in ("/docs", "/redoc", "/openapi.json"):
                assert (await c.get(path)).status_code == 404


@pytest.mark.asyncio
async def test_scheduler_retries_a_failed_purge_without_a_new_backup(due_env, monkeypatch):
    from services import scheduler as scheduler_mod

    backups: list[date] = []
    original = backup.run_backup
    monkeypatch.setattr(backup, "run_backup", lambda day: (backups.append(day), original(day))[1])
    outcomes = [RuntimeError("locked"), None]

    async def fake_purge(session, before):
        outcome = outcomes.pop(0)
        if outcome:
            raise outcome
        return 0

    monkeypatch.setattr(scheduler_mod, "purge_processed_events", fake_purge)
    scheduler = _scheduler([datetime(2026, 12, 25, 3, 0, tzinfo=UTC)])
    await scheduler.tick()
    assert scheduler.last_ok is False
    await scheduler.tick()
    assert scheduler.last_ok is True
    assert outcomes == []
    assert backups == [DAY]


@pytest.mark.asyncio
@pytest.mark.parametrize("backup_works", [True, False])
async def test_old_conversations_are_purged_whatever_the_backup_does(due_env, monkeypatch, backup_works):
    def fail(day: date):
        raise backup.BackupError("disk full")

    monkeypatch.setattr(config.settings, "backup_enabled", not backup_works)
    monkeypatch.setattr(backup, "run_backup", fail)
    now = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
    async with database.session_scope() as session:
        session.add(Household(id="h", name="h"))
        await session.flush()
        await add_exchange(
            session, household_id="h", line_user_id="u", question="q", answer="a", now=now - timedelta(days=31)
        )
        await session.commit()
    await _scheduler([now]).tick()
    async with database.session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(ConversationMessage)) == 0
