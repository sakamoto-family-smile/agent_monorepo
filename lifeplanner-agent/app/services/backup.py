"""lifeplanner.db の日次バックアップ (SQLite の backup API を使う)。

backup/lifeplanner-YYYYMMDD.db に作り、整合性を確かめてから置く。BACKUP_KEEP 世代を残す。
ホストの launchd (scripts/offsite_backup.sh) は、この出力だけを外部 SSD にコピーする
(書き込み中の lifeplanner.db はコピーしない)。手動: `make backup-now`
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

import config
from sqlalchemy.engine import make_url

logger = logging.getLogger(__name__)

PREFIX = "lifeplanner-"
SUFFIX = ".db"


class BackupError(Exception):
    """バックアップを作れなかった。"""


def sqlite_path() -> Path | None:
    url = make_url(config.settings.db_url)
    if not url.drivername.startswith("sqlite") or url.database in (None, "", ":memory:"):
        return None
    return Path(url.database)


def backup_dir() -> Path | None:
    if config.settings.backup_dir:
        return Path(config.settings.backup_dir)
    db = sqlite_path()
    return db.parent / "backup" if db else None


def backup_path(directory: Path, day: date) -> Path:
    return directory / f"{PREFIX}{day:%Y%m%d}{SUFFIX}"


def latest_backup() -> Path | None:
    directory = backup_dir()
    files = sorted(directory.glob(f"{PREFIX}*{SUFFIX}")) if directory else []
    return files[-1] if files else None


def _copy(db: Path, dest: Path) -> None:
    tmp = dest.with_suffix(".db.part")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise BackupError(f"integrity_check: {result}")
        # バックアップは単体で開けるよう WAL にしない
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.close()
        tmp.chmod(0o600)
        os.replace(tmp, dest)
    finally:
        dst.close()
        src.close()
        tmp.unlink(missing_ok=True)


def prune(directory: Path, keep: int) -> list[Path]:
    removed = sorted(directory.glob(f"{PREFIX}*{SUFFIX}"))[:-keep]
    for path in removed:
        path.unlink()
    return removed


def run_backup(day: date) -> Path:
    """同期処理 (asyncio.to_thread で呼ぶ)。作ったファイルを返す。"""
    db, directory = sqlite_path(), backup_dir()
    if db is None or directory is None:
        raise BackupError("SQLite ではないのでバックアップしません")
    if not db.exists():
        raise BackupError(f"{db.name} がありません")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = backup_path(directory, day)
    _copy(db, dest)
    prune(directory, config.settings.backup_keep)
    logger.info("backup written: %s (%d bytes)", dest.name, dest.stat().st_size)
    return dest


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        run_backup(date.today())
    except BackupError as e:
        logger.error("backup failed: %s", e)
        sys.exit(1)
