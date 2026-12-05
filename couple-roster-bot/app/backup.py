"""roster.db の日次バックアップ (SQLite のときだけ。コンテナの中で SQLite の backup API を使う)。

data/backup/roster-YYYYMMDD.db に作り、整合性を確かめてから置く。BACKUP_KEEP 世代を残す。
ホストの launchd (scripts/offsite_backup.sh) は、この出力だけを外部 SSD にコピーする
(書き込み中の roster.db はコピーしない)。Postgres (Cloud SQL) のときは Cloud SQL のバックアップに任せる。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import date
from pathlib import Path

from sqlalchemy.engine import make_url

from app.config import Settings
from app.db.engine import normalize_url

logger = logging.getLogger(__name__)

PREFIX = "roster-"
SUFFIX = ".db"


class BackupError(Exception):
    pass


def sqlite_path(settings: Settings) -> Path | None:
    url = normalize_url(settings.database_url)
    if not url.startswith("sqlite"):
        return None
    database = make_url(url).database
    return Path(database) if database and database != ":memory:" else None


def backup_dir(settings: Settings) -> Path | None:
    if settings.backup_dir:
        return Path(settings.backup_dir)
    db = sqlite_path(settings)
    return db.parent / "backup" if db else None


def backup_path(directory: Path, day: date) -> Path:
    return directory / f"{PREFIX}{day:%Y%m%d}{SUFFIX}"


def run_backup(settings: Settings, day: date) -> Path:
    """同期処理 (asyncio.to_thread で呼ぶ)。作ったファイルを返す。"""
    db = sqlite_path(settings)
    directory = backup_dir(settings)
    if db is None or directory is None:
        raise BackupError("SQLite ではないのでバックアップしません (Cloud SQL のバックアップを使う)")
    if not db.exists():
        raise BackupError(f"{db.name} がありません")
    directory.mkdir(parents=True, exist_ok=True)
    dest = backup_path(directory, day)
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
    finally:
        dst.close()
        src.close()
    try:
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    prune(directory, settings.backup_keep)
    logger.info("backup written: %s (%d bytes)", dest.name, dest.stat().st_size)
    return dest


def prune(directory: Path, keep: int) -> list[Path]:
    files = sorted(directory.glob(f"{PREFIX}*{SUFFIX}"))
    removed = files[:-keep] if keep > 0 else []
    for path in removed:
        path.unlink()
    return removed
