"""定期処理 (backend のプロセスの中で 1 分おきに見る)。BACKUP_SCHEDULE_ENABLED=true のときだけ動かす。

- 毎日 BACKUP_HOUR (既定 3 時) 以降に、その日のバックアップがまだなければ作る (SQLite のときだけ)。
  あわせて、論理削除から PURGE_AFTER_DAYS (既定 30 日) を過ぎた人と、期限切れの取り込み・写真の読み取りの下書きの中身を消す。
  Mac mini が止まっていて過ぎた分は、起動後すぐに作る
- HEALTHCHECK_PING_URL があれば 5 分おきに ping する (止まったら Healthchecks.io から知らせが来る)。
  バックアップに失敗したら /fail に ping する (LINE の push は使わない)
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx

from app import backup
from app.deps import Deps
from app.importer import store
from app.ocr import store as ocr_store
from app.repositories import entries as repo

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
PING_INTERVAL = timedelta(minutes=5)
PING_TIMEOUT = 10.0


def daily_maintenance(deps: Deps, day: date, now: datetime) -> None:
    """同期処理。バックアップ (SQLite のとき) → 論理削除の掃除。"""
    settings = deps.settings
    if backup.sqlite_path(settings) is not None:
        backup.run_backup(settings, day)
    with deps.engine.begin() as conn:
        purged = repo.purge_deleted(conn, now - timedelta(days=settings.purge_after_days))
        # 取り込みの下書きは 24 時間で期限切れにし、行の中身 (個人情報) を消す
        store.expire_old(conn, now)
        # 写真の読み取りの下書きも 24 時間で読み取った中身を消す
        ocr_store.expire_old(conn, now)
    if purged:
        logger.info("purged %d deleted entries", purged)


@dataclass
class Scheduler:
    deps: Deps
    http: httpx.AsyncClient | None = None
    last_ping: datetime | None = None
    last_done: date | None = None
    last_ok: bool = True

    def _due(self, local: datetime) -> bool:
        settings = self.deps.settings
        if local.hour < settings.backup_hour or self.last_done == local.date():
            return False
        directory = backup.backup_dir(settings)
        # 再起動の直後に同じ日の分を作り直さない
        if directory is not None and backup.backup_path(directory, local.date()).exists():
            self.last_done = local.date()
            return False
        return True

    async def _maintain_if_due(self, now: datetime) -> bool:
        local = now.astimezone(self.deps.settings.tz)
        if not self._due(local):
            return True
        try:
            await asyncio.to_thread(daily_maintenance, self.deps, local.date(), now)
        except Exception:  # 知らせて、次の tick でやり直す
            logger.exception("daily maintenance failed")
            return False
        self.last_done = local.date()
        return True

    async def tick(self) -> None:
        now = self.deps.clock()
        ok = await self._maintain_if_due(now)
        # 失敗したとき・失敗から戻ったときは、5 分を待たずに知らせる
        changed = ok != self.last_ok
        self.last_ok = ok
        if self.deps.settings.healthcheck_ping_url and (
            not ok or changed or self.last_ping is None or now - self.last_ping >= PING_INTERVAL
        ):
            await self._ping(ok)
            self.last_ping = now

    async def _ping(self, ok: bool) -> None:
        url = self.deps.settings.healthcheck_ping_url.rstrip("/")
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
