"""inbox の取り込み・push 通知・取り込み忘れの通知。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import config
import pytest
from models.db import ImportBatch
from services import database, inbox
from services.inbox import InboxWatcher, inbox_dir
from services.line_client import set_line_bot_client
from services.scheduler import Scheduler
from services.stale_notice import notice_if_stale
from sqlalchemy import func, select

from tests.fixtures.build_sample_csv import build_csv

APRIL = "収入・支出詳細_2026-04-01_2026-04-30.csv"


class PushClient:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, str]] = []
        self.broken_users: set[str] = set()

    async def push_text(self, *, line_user_id: str, text: str, quick_replies=(), link=None) -> None:
        if line_user_id in self.broken_users:
            raise RuntimeError(f"cannot push to {line_user_id}")
        self.pushed.append((line_user_id, text))


@pytest.fixture
def line(client, monkeypatch):
    monkeypatch.setattr(config.settings, "allowed_line_users", {"U_alice": "", "U_bob": ""})
    monkeypatch.setattr(config.settings, "inbox_enabled", True)
    inbox_dir().mkdir()
    stub = PushClient()
    set_line_bot_client(stub)
    yield stub
    set_line_bot_client(None)


async def _batch_count() -> int:
    async with database.session_scope() as session:
        return await session.scalar(select(func.count()).select_from(ImportBatch))


# ---- inbox ----


async def test_file_is_imported_once_it_stops_growing(line):
    path = inbox_dir() / APRIL
    watcher = InboxWatcher()
    path.write_bytes(build_csv()[:100])
    assert await watcher.scan()
    path.write_bytes(build_csv())
    assert await watcher.scan()
    assert await _batch_count() == 0  # まだ大きさが変わっている

    assert await watcher.scan()
    assert await _batch_count() == 1
    assert not path.exists()
    assert [user for user, _ in line.pushed] == ["U_alice", "U_bob"]
    assert "2026年4月分を取り込みました" in line.pushed[0][1]


async def test_unreadable_file_is_moved_and_reported(line, monkeypatch):
    (inbox_dir() / "bad.csv").write_bytes(b"a,b\n1,2\n")
    (inbox_dir() / "big.csv").write_bytes(b"x" * 300)
    monkeypatch.setattr(inbox, "MAX_CSV_BYTES", 200)
    watcher = InboxWatcher()
    await watcher.scan()
    assert await watcher.scan()
    assert sorted(p.name for p in (inbox_dir() / "failed").iterdir()) == ["bad.csv", "big.csv"]
    assert len(line.pushed) == 4
    assert "取り込めませんでした" in line.pushed[0][1]


async def test_failed_file_does_not_overwrite_an_older_one(line):
    watcher = InboxWatcher()
    for body in (b"a,b\n1,2\n", b"c,d\n3,4\n"):
        (inbox_dir() / "bad.csv").write_bytes(body)
        await watcher.scan()
        await watcher.scan()
    assert len(list((inbox_dir() / "failed").iterdir())) == 2


async def test_unexpected_error_keeps_the_file_for_retry(line, monkeypatch):
    original = inbox.receive_csv

    async def broken(*args, **kwargs):
        raise RuntimeError("locked")

    path = inbox_dir() / APRIL
    path.write_bytes(build_csv())
    watcher = InboxWatcher()
    await watcher.scan()
    monkeypatch.setattr(inbox, "receive_csv", broken)
    assert not await watcher.scan()
    assert path.exists()
    monkeypatch.setattr(inbox, "receive_csv", original)
    assert await watcher.scan()
    assert not path.exists()


async def test_other_files_and_links_are_ignored(line, tmp_path):
    (tmp_path / "outside.csv").write_bytes(build_csv())
    (inbox_dir() / "link.csv").symlink_to(tmp_path / "outside.csv")
    (inbox_dir() / "note.txt").write_text("memo")
    (inbox_dir() / ".hidden.csv").write_bytes(build_csv())
    watcher = InboxWatcher()
    await watcher.scan()
    assert await watcher.scan()
    assert await _batch_count() == 0


async def test_scheduler_reads_inbox_without_making_backups(line, tmp_path):
    (inbox_dir() / APRIL).write_bytes(build_csv())
    scheduler = Scheduler(clock=lambda: datetime(2026, 12, 25, 4, 0, tzinfo=UTC))
    await scheduler.tick()
    await scheduler.tick()
    assert await _batch_count() == 1
    assert not (tmp_path / "backup").exists()


# ---- 取り込み忘れ ----


async def _import_at(client, created_at: datetime) -> None:
    files = {"file": (APRIL, build_csv(), "text/csv")}
    assert (await client.post("/api/upload", files=files)).status_code == 200
    async with database.session_scope() as session:
        batch = await session.scalar(select(ImportBatch))
        batch.created_at = created_at
        await session.commit()


async def test_stale_notice_is_sent_once(client, line):
    last = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    await _import_at(client, last)
    assert not await notice_if_stale(last + timedelta(days=34))
    assert await notice_if_stale(last + timedelta(days=35))
    assert not await notice_if_stale(last + timedelta(days=36))
    assert len(line.pushed) == 2
    assert "35 日" in line.pushed[0][1]


async def test_stale_notice_reaches_others_and_retries_when_nobody_got_it(client, line, caplog):
    last = datetime(2026, 11, 1, tzinfo=UTC)
    await _import_at(client, last)
    now = last + timedelta(days=40)
    line.broken_users = {"U_alice", "U_bob"}
    assert not await notice_if_stale(now)
    assert "U_alice" not in caplog.text
    line.broken_users = {"U_alice"}
    assert await notice_if_stale(now)
    assert [user for user, _ in line.pushed] == ["U_bob"]


async def test_no_stale_notice_without_imports_or_when_disabled(client, line, monkeypatch):
    now = datetime(2026, 12, 25, tzinfo=UTC)
    assert not await notice_if_stale(now)
    await _import_at(client, now - timedelta(days=100))
    monkeypatch.setattr(config.settings, "stale_notice_days", 0)
    assert not await notice_if_stale(now)


async def test_scheduler_sends_stale_notice_only_in_the_daytime(client, line):
    await _import_at(client, datetime(2026, 11, 1, tzinfo=UTC))
    now = [datetime(2026, 12, 25, 8, 59, tzinfo=UTC)]
    scheduler = Scheduler(clock=lambda: now[0])
    await scheduler.tick()
    assert line.pushed == []
    now[0] += timedelta(minutes=1)
    await scheduler.tick()
    assert len(line.pushed) == 2
