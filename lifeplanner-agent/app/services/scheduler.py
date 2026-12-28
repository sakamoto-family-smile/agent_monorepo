"""定期処理 (API のプロセスの中で 1 分おきに見る)。BACKUP_ENABLED・INBOX_ENABLED・ANALYST_ENABLED・
RECEIPT_ENABLED のどれかのとき動かす。

- INBOX_ENABLED なら inbox/ に置かれた CSV を取り込む (services/inbox.py)
- 取り込みがしばらく無ければ、LINE で 1 回だけ知らせる (services/stale_notice.py)
- 1 日 1 回、古い処理済みイベントと、30 日を過ぎた会話と、期限の過ぎたレシートの写真を消す
  (バックアップの成否によらない)
- RECEIPT_ENABLED なら、読み取れなかったレシートを、昼間に 1 分に 1 枚まで読み直す (services/receipts/maintenance.py)
- BACKUP_ENABLED なら、毎日 BACKUP_HOUR (既定 3 時) 以降に、その日のバックアップがまだなければ作る。
  Mac mini が止まっていて過ぎた分は、起動後すぐに作る
- HEALTHCHECK_PING_URL があれば 5 分おきに ping する (止まったら Healthchecks.io から知らせが来る)。
  バックアップや inbox の確認に失敗したら /fail に ping する
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import config
import httpx
from repositories.conversation import purge_conversations
from repositories.processed_event import purge_processed_events
from services import backup, database, stale_notice
from services.inbox import InboxWatcher
from services.receipts import maintenance as receipts

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
PING_INTERVAL = timedelta(minutes=5)
PING_TIMEOUT = 10.0
# 夜中に通知を鳴らさない
STALE_CHECK_HOUR = 9
RECEIPT_RETRY_HOUR = 9
# LINE の再送はこれよりずっと早く終わる
PROCESSED_EVENT_RETENTION = timedelta(days=7)
CONVERSATION_RETENTION = timedelta(days=30)


def _local_now() -> datetime:
    return datetime.now().astimezone()


@dataclass
class Scheduler:
    http: httpx.AsyncClient | None = None
    clock: Callable[[], datetime] = _local_now
    last_ping: datetime | None = None
    last_done: date | None = None
    last_purge: date | None = None
    last_ok: bool = True
    inbox: InboxWatcher = field(default_factory=InboxWatcher)
    last_stale_check: date | None = None

    def _is_due(self, now: datetime) -> bool:
        return (
            config.settings.backup_enabled
            and now.hour >= config.settings.backup_hour
            and self.last_done != now.date()
        )

    @staticmethod
    def _has_backup(day: date) -> bool:
        directory = backup.backup_dir()
        return directory is not None and backup.backup_path(directory, day).exists()

    async def _purge_if_due(self, now: datetime) -> bool:
        if self.last_purge == now.date():
            return True
        try:
            async with database.session_scope() as session:
                await purge_processed_events(
                    session, now.astimezone(UTC) - PROCESSED_EVENT_RETENTION
                )
                await purge_conversations(session, now.astimezone(UTC) - CONVERSATION_RETENTION)
                await receipts.purge_images(session, now)
        except Exception:  # 知らせて、次の tick でやり直す
            logger.exception("daily purge failed")
            return False
        self.last_purge = now.date()
        return True

    async def _backup_if_due(self, now: datetime) -> bool:
        if not self._is_due(now):
            return True
        try:
            # 再起動の直後には、同じ日の分を作り直さない
            if not self._has_backup(now.date()):
                await asyncio.to_thread(backup.run_backup, now.date())
        except Exception:  # 知らせて、次の tick でやり直す
            logger.exception("daily backup failed")
            return False
        self.last_done = now.date()
        return True

    async def _check_inbox(self) -> bool:
        if not config.settings.inbox_enabled:
            return True
        try:
            return await self.inbox.scan()
        except Exception:  # 知らせて、次の tick でやり直す
            logger.exception("inbox check failed")
            return False

    async def _notice_if_stale(self, now: datetime) -> None:
        """1 日 1 回、昼間に確かめる。送れなくても翌日にまた試す。"""
        if now.hour < STALE_CHECK_HOUR or self.last_stale_check == now.date():
            return
        self.last_stale_check = now.date()
        try:
            await stale_notice.notice_if_stale(now)
        except Exception:
            logger.exception("stale notice failed")

    async def _retry_receipt(self, now: datetime) -> None:
        if not config.settings.receipt_enabled or now.hour < RECEIPT_RETRY_HOUR:
            return
        try:
            await receipts.retry_one(now.date())
        except Exception:
            logger.exception("receipt retry failed")

    async def tick(self) -> None:
        now = self.clock()
        # 古い会話を消してから写す
        maintained = [await self._purge_if_due(now), await self._backup_if_due(now)]
        ok = await self._check_inbox() and all(maintained)
        await self._notice_if_stale(now)
        await self._retry_receipt(now)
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
