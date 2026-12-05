"""日次バックアップ・論理削除の掃除・死活監視 (SQLite の DB で確かめる。掃除は Postgres でも)。"""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from app import backup
from app.cli import main as cli_main
from app.db.tables import entries, entry_history
from app.repositories import entries as repo
from app.scheduler import Scheduler

from conftest import HUSBAND, START, Env, add


@pytest.fixture
def sqlite_env(env: Env) -> Env:
    if not env.deps.settings.is_sqlite:
        pytest.skip("バックアップは SQLite のときだけ")
    return env


def _backups(env: Env) -> list[str]:
    directory = backup.backup_dir(env.deps.settings)
    assert directory is not None
    return sorted(p.name for p in directory.glob("roster-*.db"))


def test_backup_is_consistent_and_pruned(sqlite_env: Env) -> None:
    env = sqlite_env
    add(env.engine)
    settings = replace(env.deps.settings, backup_keep=2)
    for d in (1, 2, 3):
        backup.run_backup(settings, date(2026, 12, d))
    assert _backups(env) == ["roster-20261202.db", "roster-20261203.db"]
    path = backup.backup_dir(settings) / "roster-20261203.db"  # type: ignore[operator]
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert conn.execute("SELECT count(*) FROM entries").fetchone()[0] == 1
    finally:
        conn.close()


def test_backup_dir_and_errors(tmp_path: Path) -> None:
    from conftest import make_settings

    pg = make_settings("postgresql+psycopg://u:p@h/db")
    assert backup.sqlite_path(pg) is None
    assert backup.backup_dir(pg) is None
    with pytest.raises(backup.BackupError, match="SQLite ではない"):
        backup.run_backup(pg, date(2026, 12, 5))
    missing = make_settings(f"sqlite:///{tmp_path / 'none.db'}")
    with pytest.raises(backup.BackupError, match="ありません"):
        backup.run_backup(missing, date(2026, 12, 5))
    custom = make_settings(f"sqlite:///{tmp_path / 'r.db'}", backup_dir=str(tmp_path / "bk"))
    assert backup.backup_dir(custom) == tmp_path / "bk"


def test_purge_deleted_after_days(env: Env) -> None:
    old = add(env.engine, name="古い")
    recent = add(env.engine, name="最近")
    keep = add(env.engine, name="残す")
    with env.engine.begin() as conn:
        repo.delete(conn, old.id, HUSBAND, START - timedelta(days=31), expected_version=1)
        repo.delete(conn, recent.id, HUSBAND, START - timedelta(days=29), expected_version=1)
        assert repo.purge_deleted(conn, START - timedelta(days=30)) == 1
    with env.engine.connect() as conn:
        ids = {r[0] for r in conn.execute(sa.select(entries.c.id))}
        history_ids = {r[0] for r in conn.execute(sa.select(entry_history.c.entry_id))}
    assert ids == {recent.id, keep.id}
    assert old.id not in history_ids


class _Pings:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def client(self) -> httpx.AsyncClient:
        def handler(req: httpx.Request) -> httpx.Response:
            self.urls.append(str(req.url))
            return httpx.Response(200)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_scheduler_runs_once_per_day_after_hour(sqlite_env: Env) -> None:
    env = sqlite_env
    add(env.engine)
    env.set_settings(healthcheck_ping_url="https://hc-ping.com/abc", backup_hour=3)
    pings = _Pings()
    sched = Scheduler(env.deps, http=pings.client())
    env.clock.now = START.replace(hour=17)  # 2026-12-06 02:00 JST (3 時より前)
    await sched.tick()
    assert _backups(env) == []
    env.clock.advance(hours=1, minutes=10)  # 03:10 JST
    await sched.tick()
    assert _backups(env) == ["roster-20261206.db"]
    env.clock.advance(minutes=1)
    await sched.tick()  # 同じ日は作り直さない・ping は 5 分おき
    assert _backups(env) == ["roster-20261206.db"]
    assert pings.urls == ["https://hc-ping.com/abc", "https://hc-ping.com/abc"]


async def test_scheduler_skips_when_file_exists_after_restart(sqlite_env: Env) -> None:
    env = sqlite_env
    add(env.engine)
    env.clock.now = START  # 10:00 JST
    backup.run_backup(env.deps.settings, date(2026, 12, 5))
    before = (backup.backup_dir(env.deps.settings) / "roster-20261205.db").stat().st_mtime_ns  # type: ignore[operator]
    await Scheduler(env.deps).tick()
    after = (backup.backup_dir(env.deps.settings) / "roster-20261205.db").stat().st_mtime_ns  # type: ignore[operator]
    assert before == after


async def test_scheduler_pings_fail_and_retries(sqlite_env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env = sqlite_env
    env.set_settings(healthcheck_ping_url="https://hc-ping.com/abc/")
    pings = _Pings()
    sched = Scheduler(env.deps, http=pings.client())

    def boom(*_a, **_k):
        raise backup.BackupError("disk full")

    monkeypatch.setattr(backup, "run_backup", boom)
    await sched.tick()
    assert pings.urls == ["https://hc-ping.com/abc/fail"]
    monkeypatch.undo()
    add(env.engine)
    env.clock.advance(minutes=1)
    await sched.tick()
    assert _backups(env) == ["roster-20261205.db"]
    assert pings.urls[-1] == "https://hc-ping.com/abc"


async def test_scheduler_on_postgres_only_purges(env: Env) -> None:
    if env.deps.settings.is_sqlite:
        pytest.skip("Postgres のときの動き")
    old = add(env.engine)
    with env.engine.begin() as conn:
        repo.delete(conn, old.id, HUSBAND, START - timedelta(days=40), expected_version=1)
    await Scheduler(env.deps).tick()
    with env.engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(entries)).scalar_one() == 0


def test_cli_backup(sqlite_env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    add(sqlite_env.engine)
    assert cli_main(["backup"], sqlite_env.deps.settings) == 0
    assert len(_backups(sqlite_env)) == 1
    assert "done:" in capsys.readouterr().out
