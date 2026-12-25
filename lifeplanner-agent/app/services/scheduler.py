"""定期処理 (API のプロセスの中で 1 分おきに見る)。BACKUP_ENABLED=true のときだけ動かす。

- 毎日 BACKUP_HOUR (既定 3 時) 以降に、その日のバックアップがまだなければ作り、
  古い処理済みイベントを消す。Mac mini が止まっていて過ぎた分は、起動後すぐに作る
- HEALTHCHECK_PING_URL があれば 5 分おきに ping する (止まったら Healthchecks.io から知らせが来る)。
  バックアップに失敗したら /fail に ping する
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import config
import httpx
from repositories.processed_event import purge_processed_events
from services import backup, database

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
PING_INTERVAL = timedelta(minutes=5)
PING_TIMEOUT = 10.0
# LINE の再送はこれよりずっと早く終わる
PROCESSED_EVENT_RETENTION = timedelta(days=7)


def _local_now() -> datetime:
    return datetime.now().astimezone()


@dataclass
class Scheduler:
    http: httpx.AsyncClient | None = None
    clock: Callable[[], datetime] = _local_now
    last_ping: datetime | None = None
    last_done: date | None = None
    last_ok: bool = True

    def _is_due(self, now: datetime) -> bool:
        return now.hour >= config.settings.backup_hour and self.last_done != now.date()

    @staticmethod
    def _has_backup(day: date) -> bool:
        directory = backup.backup_dir()
        return directory is not None and backup.backup_path(directory, day).exists()

    async def _maintain_if_due(self, now: datetime) -> bool:
        if not self._is_due(now):
            return True
        try:
            # 再起動の直後や、後ろの処理だけのやり直しでは、同じ日の分を作り直さない
            if not self._has_backup(now.date()):
                await asyncio.to_thread(backup.run_backup, now.date())
            async with database.session_scope() as session:
                await purge_processed_events(
                    session, now.astimezone(UTC) - PROCESSED_EVENT_RETENTION
                )
        except Exception:  # 知らせて、次の tick でやり直す
            logger.exception("daily maintenance failed")
            return False
        self.last_done = now.date()
        return True

    async def tick(self) -> None:
        now = self.clock()
        ok = await self._maintain_if_due(now)
        # 失敗したとき・失敗から戻ったときは、5 分を待たずに知らせる
        changed = ok != self.last_ok
        self.last_ok = ok
        if config.settings.healthcheck_ping_url and (
            not ok
            or changed
            or self.last_ping is None
            or now - self.last_ping >= PING_INTERVAL
        ):
            await self._ping(ok)
            self.last_ping = now

    async def _ping(self, ok: bool) -> None:
        url = config.settings.healthcheck_ping_url.rstrip("/")
        client = self.http or httpx.AsyncClient(timeout=PING_TIMEOUT)
        try:
            await client.get(url if ok else f"{url}/fail")
        except httpx.HTTPError as e:
            logger.warning("healthcheck ping failed: %s", type(e).__name__)
        finally:
            if self.http is None:
                await client.aclose()

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # ループを止めない
                logger.exception("scheduler tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=TICK_SECONDS)
            except TimeoutError:
                pass
