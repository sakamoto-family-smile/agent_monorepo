"""取り込んだ CSV の原本の保管 (<DATA_DIR>/archive/)。DB を作り直せるように残す。"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import config

_NAME_HASH_LENGTH = 12


def archive_dir() -> Path:
    return Path(config.settings.data_dir) / "archive"


def save(raw: bytes, sha256: str) -> str:
    """本人だけが読めるファイルとして保存し、ファイル名を返す。"""
    directory = archive_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = f"{datetime.now(UTC):%Y%m%dT%H%M%S%f}_{sha256[:_NAME_HASH_LENGTH]}.csv"
    fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    return name


def load(name: str, sha256: str) -> bytes:
    """保存したときと同じ中身であることを確かめて返す。"""
    try:
        raw = (archive_dir() / name).read_bytes()
    except FileNotFoundError as e:
        raise ValueError("原本の CSV が見つかりません。もう一度送ってください") from e
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("原本の CSV が壊れています。もう一度送ってください")
    return raw


def discard(name: str) -> None:
    (archive_dir() / name).unlink(missing_ok=True)
