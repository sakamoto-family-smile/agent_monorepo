"""<DATA_DIR>/inbox/ に置かれた CSV の取り込み。

取り込めたファイルは inbox から消し (原本は archive/ にある)、読めなかったものは
inbox/failed/ に移す。どちらも結果を LINE で知らせる。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import config
from services import database
from services.import_service import MAX_CSV_BYTES, import_csv
from services.import_text import format_outcome
from services.line_push import push_to_household

logger = logging.getLogger(__name__)

FAILED_DIR = "failed"

_Stamp = tuple[int, int]  # (サイズ, 更新時刻)


def inbox_dir() -> Path:
    return Path(config.settings.data_dir) / "inbox"


def _csv_files() -> dict[Path, _Stamp]:
    directory = inbox_dir()
    if not directory.is_dir():
        return {}
    files = sorted(
        p
        for p in directory.iterdir()
        if p.suffix.lower() == ".csv"
        and not p.name.startswith(".")
        and p.is_file()
        and not p.is_symlink()
    )
    stats = {p: p.stat() for p in files}
    return {p: (s.st_size, s.st_mtime_ns) for p, s in stats.items()}


def _move_to_failed(path: Path) -> None:
    failed = path.parent / FAILED_DIR
    failed.mkdir(mode=0o700, exist_ok=True)
    target = failed / path.name
    if target.exists():
        target = failed / f"{path.stem}_{time.time_ns()}{path.suffix}"
    os.replace(path, target)


async def _import_file(path: Path, size: int) -> None:
    try:
        if size > MAX_CSV_BYTES:
            raise ValueError("ファイルが大きすぎます (5MB まで)")
        async with database.session_scope() as session:
            outcome = await import_csv(
                session,
                config.settings.line_household_id,
                path.read_bytes(),
                file_name=path.name,
                source="inbox",
            )
    except ValueError as e:
        logger.warning("inbox: could not read a CSV (moved to %s/)", FAILED_DIR)
        _move_to_failed(path)
        await push_to_household(f"inbox の CSV を取り込めませんでした: {e}")
        return
    path.unlink()
    await push_to_household(format_outcome(outcome))


@dataclass
class InboxWatcher:
    """前回の確認からサイズと更新時刻が変わっていないファイルだけを読む (コピー途中を避ける)。"""

    _seen: dict[Path, _Stamp] = field(default_factory=dict)

    async def scan(self) -> bool:
        """1 件でも処理に失敗したら False。失敗したファイルは残し、次の確認でやり直す。"""
        current = _csv_files()
        stable = [p for p, stamp in current.items() if self._seen.get(p) == stamp]
        self._seen = current
        ok = True
        for path in stable:
            try:
                await _import_file(path, current[path][0])
            except Exception:
                logger.exception("inbox: import failed")
                ok = False
        return ok
