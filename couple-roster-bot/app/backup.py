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
# 取り込みの確定の直前の写し (日次の世代とは別に数える)
SNAPSHOT_PREFIX = "pre-import-"
SNAPSHOT_KEEP = 5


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


def _resolve(settings: Settings) -> tuple[Path, Path]:
    db = sqlite_path(settings)
    directory = backup_dir(settings)
    if db is None or directory is None:
        raise BackupError("SQLite ではないのでバックアップしません (Cloud SQL のバックアップを使う)")
    if not db.exists():
        raise BackupError(f"{db.name} がありません")
    directory.mkdir(parents=True, exist_ok=True)
    return db, directory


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
    finally:
        dst.close()
        src.close()
    try:
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def run_backup(settings: Settings, day: date) -> Path:
    """同期処理 (asyncio.to_thread で呼ぶ)。作ったファイルを返す。"""
    db, directory = _resolve(settings)
    dest = backup_path(directory, day)
    _copy(db, dest)
    prune(directory, settings.backup_keep)
    logger.info("backup written: %s (%d bytes)", dest.name, dest.stat().st_size)
    return dest


def snapshot_before_import(settings: Settings, import_id: int) -> Path | None:
    """取り込みを確定する直前の写し (SQLite のときだけ)。日次とは別の名前で、新しい 5 個を残す。"""
    if sqlite_path(settings) is None:
        return None
    db, directory = _resolve(settings)
    dest = directory / f"{SNAPSHOT_PREFIX}{import_id:06d}{SUFFIX}"
    _copy(db, dest)
    prune(directory, SNAPSHOT_KEEP, prefix=SNAPSHOT_PREFIX)
    logger.info("snapshot before import written: %s", dest.name)
    return dest


def prune(directory: Path, keep: int, prefix: str = PREFIX) -> list[Path]:
    files = sorted(directory.glob(f"{prefix}*{SUFFIX}"))
    removed = files[:-keep] if keep > 0 else []
    for path in removed:
        path.unlink()
    return removed
