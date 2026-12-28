"""レシートの写真の保管 (<DATA_DIR>/receipts/) と、容量の上限。

消した写真の名前は deleted.txt に残す。scripts/offsite_backup.sh が、外部 SSD からも同じ写真を消す。
"""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import config

MB = 1024 * 1024
WARN_RATIO = 0.8
MIN_FREE_BYTES = 5 * 1024 * MB
DELETED_LIST = "deleted.txt"
_NAME_HASH_LENGTH = 12
_NAME_TIME = "%Y%m%dT%H%M%S%f"
_SUFFIX = ".webp"


class StorageFullError(Exception):
    """写真の合計が上限に達したか、ディスクの空きが少ない。"""


def receipts_dir() -> Path:
    return Path(config.settings.data_dir) / "receipts"


def used_bytes() -> int:
    return sum(p.stat().st_size for p in receipts_dir().glob(f"*{_SUFFIX}"))


def _limit_bytes() -> int:
    return config.settings.receipt_storage_max_mb * MB


def save(image: bytes, sha256: str) -> str:
    """本人だけが読めるファイルとして保存し、ファイル名を返す。期限前の写真を消して空けることはしない。"""
    directory = receipts_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if used_bytes() + len(image) > _limit_bytes():
        raise StorageFullError("limit")
    if shutil.disk_usage(directory).free < MIN_FREE_BYTES:
        raise StorageFullError("disk")
    name = f"{datetime.now(UTC).strftime(_NAME_TIME)}_{sha256[:_NAME_HASH_LENGTH]}{_SUFFIX}"
    _write(directory / name, image, os.O_EXCL)
    return name


def crossed_warning(image_bytes: int) -> bool:
    """いま保存した image_bytes の分で、上限の 8 割を超えたか (超えたときの 1 回だけ True)。"""
    used, line = used_bytes(), _limit_bytes() * WARN_RATIO
    return used - image_bytes < line <= used


def load(name: str) -> bytes:
    return (receipts_dir() / name).read_bytes()


def discard(name: str) -> None:
    """先に名前を残す。途中で止まっても、外部 SSD 側に消し残しが出ない。"""
    directory = receipts_dir()
    _write(directory / DELETED_LIST, f"{name}\n".encode(), os.O_APPEND)
    (directory / name).unlink(missing_ok=True)


def discard_before(cutoff: datetime) -> int:
    """名前の日時で判断する。DB に行が無い写真 (保存の途中で止まったもの) も消える。"""
    limit = cutoff.astimezone(UTC).strftime(_NAME_TIME)
    old = [p.name for p in receipts_dir().glob(f"*{_SUFFIX}") if p.name < limit]
    for name in old:
        discard(name)
    return len(old)


def _write(path: Path, data: bytes, flag: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | flag, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
