"""アプリ全体で共有するもの (設定・DB・LINE・ID トークンの検証・時計)。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.engine import Engine

from app.config import Settings
from app.liff.auth import IdTokenVerifier
from app.line.api import LineApi
from app.ocr.reader import CardReader
from app.sheets.client import SheetsClient

Clock = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Deps:
    settings: Settings
    engine: Engine
    line: LineApi
    verifier: IdTokenVerifier
    clock: Clock = utcnow
    # スプレッドシート (未設定なら None)
    sheets: SheetsClient | None = None
    # 写真の読み取り (OCR_ENABLED のときだけ)
    ocr: CardReader | None = None
