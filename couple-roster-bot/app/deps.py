"""アプリ全体で共有するもの (設定・DB・LINE・時計)。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.engine import Engine

from app.config import Settings
from app.line.api import LineApi

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Deps:
    settings: Settings
    engine: Engine
    line: LineApi
    clock: Clock = utcnow
