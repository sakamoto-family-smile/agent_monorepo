"""時刻の補助。"""

from __future__ import annotations

from datetime import UTC, datetime


def as_utc(value: datetime) -> datetime:
    """SQLite はタイムゾーンを保存しないので、読んだ値を UTC として扱う。"""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value
