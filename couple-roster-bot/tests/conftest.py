"""共通の fixture。

DB を使うテストは SQLite と Postgres の両方で流す (PROPOSAL-0021 §4.7)。
Postgres は ROSTER_TEST_POSTGRES_URL があるときだけ (CI はサービスコンテナ、手元は docker で立てる)。
そのデータベースは毎回 public スキーマを作り直すので、テスト専用のものを指定すること。

    docker run --rm -d -p 55433:5432 -e POSTGRES_PASSWORD=postgres --name roster-pg postgres:16
    ROSTER_TEST_POSTGRES_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55433/postgres uv run pytest
"""
from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.config import Settings
from app.db import engine as db
from app.deps import Deps
from app.domain import EntryInput
from app.liff.auth import IdTokenError, VerifiedUser
from app.line.events import signature
from app.main import close_deps, create_app, open_deps
from app.repositories import entries as repo
from app.sheets.client import Permission, SheetsError

PG_URL = os.environ.get("ROSTER_TEST_POSTGRES_URL", "")
SECRET = "test-channel-secret"
HUSBAND = "U" + "a" * 32
WIFE = "U" + "b" * 32
STRANGER = "U" + "c" * 32
# 並び順を決めるための ふりがなの末尾 (あいうえお順)
KANA_SUFFIX = "あいうえおかきくけこさしすせそ"
# 2026-12-05 10:00 JST
START = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)


def _reset_postgres(url: str) -> None:
    engine = sa.create_engine(db.normalize_url(url))
    with engine.begin() as conn:
        conn.execute(sa.text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(sa.text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def db_url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    """空の DB の URL (まだマイグレーションしていない)。"""
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'roster.db'}"
    if not PG_URL:
        pytest.skip("ROSTER_TEST_POSTGRES_URL が未設定")
    _reset_postgres(PG_URL)
    return PG_URL


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    db.upgrade(db_url)
    eng = db.make_engine(db_url)
    yield eng
    eng.dispose()


def make_input(**overrides: Any) -> EntryInput:
    values: dict[str, Any] = {
        "name": "山田 太郎",
        "kana": "やまだ たろう",
        "postal_code": "100-0001",
        "address1": "東京都千代田区千代田1-1",
        "relation": "親戚",
    }
    values.update(overrides)
    return EntryInput.validate(**values)


def add(engine: Engine, by: str = HUSBAND, now: datetime = START, **overrides: Any) -> repo.Entry:
    with engine.begin() as conn:
        return repo.create(conn, make_input(**overrides), by, now)


class FakeClock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


LIFF_ID = "1234567890-AbCdEfGh"
LOGIN_CHANNEL_ID = "1234567890"
# 偽の ID トークン → userId
TOKENS = {"token-husband": HUSBAND, "token-wife": WIFE, "token-stranger": STRANGER}


@dataclass
class FakeVerifier:
    calls: list[tuple[str, str]] = field(default_factory=list)

    async def verify(self, id_token: str, client_id: str) -> VerifiedUser:
        self.calls.append((id_token, client_id))
        if client_id != LOGIN_CHANNEL_ID or id_token not in TOKENS:
            raise IdTokenError("invalid")
        return VerifiedUser(user_id=TOKENS[id_token])


SA_EMAIL = "roster@proj.iam.gserviceaccount.com"
OWNER_EMAIL = "husband@example.com"
SPREADSHEET_ID = "sheet-123"


@dataclass
class FakeSheets:
    """メモリの中のスプレッドシート。sheets[名前] = 行のリスト (表示どおりの文字列)。"""

    sheets: dict[str, list[list[str]]] = field(default_factory=dict)
    perms: list[Permission] = field(
        default_factory=lambda: [
            Permission("user", "owner", OWNER_EMAIL),
            Permission("user", "writer", "wife@example.com"),
            Permission("user", "writer", SA_EMAIL),
        ]
    )
    email: str | None = SA_EMAIL
    error: SheetsError | None = None
    writes: int = 0
    meta: tuple[int, int] | None = None

    def account_email(self) -> str | None:
        return self.email

    def permissions(self, spreadsheet_id: str) -> list[Permission]:
        assert spreadsheet_id == SPREADSHEET_ID
        if self.error:
            raise self.error
        return list(self.perms)

    def read(self, spreadsheet_id: str, sheet: str) -> list[list[str]]:
        return [list(r) for r in self.sheets.get(sheet, [])]

    def replace(self, spreadsheet_id: str, sheet: str, rows: list[list[Any]], meta_columns: tuple[int, int]) -> None:
        # Sheets は数値も表示どおりの文字列で返す
        self.sheets[sheet] = [["" if c is None else str(c) for c in r] for r in rows]
        self.writes += 1
        self.meta = meta_columns


def auth(token: str = "token-husband") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class FakeLine:
    replies: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)
    pushes: list[tuple[str, list[dict[str, Any]]]] = field(default_factory=list)
    # message id → 写真の中身 (無ければ 404 相当)
    contents: dict[str, bytes] = field(default_factory=dict)
    fail: bool = False

    async def push(self, to: str, messages: list[dict[str, Any]]) -> None:
        self.pushes.append((to, messages))

    async def get_content(self, message_id: str, max_bytes: int) -> bytes:
        from app.line.api import ContentTooLarge, LineApiError

        if message_id not in self.contents:
            raise LineApiError(404, "not found")
        data = self.contents[message_id]
        if len(data) > max_bytes:
            raise ContentTooLarge(message_id)
        return data

    async def reply(self, reply_token: str, messages: list[dict[str, Any]]) -> None:
        if self.fail:
            raise RuntimeError("reply failed")
        self.replies.append((reply_token, messages))

    def last(self) -> list[dict[str, Any]]:
        return self.replies[-1][1]

    def last_text(self) -> str:
        return next(m["text"] for m in reversed(self.last()) if m["type"] == "text")


@dataclass
class FakeReader:
    """写真の読み取りの偽物。result を返すか、error を投げる。"""

    result: Any = None
    error: Exception | None = None
    images: list[bytes] = field(default_factory=list)

    async def read(self, image: bytes) -> Any:
        from app.ocr.reader import OcrResult

        self.images.append(image)
        if self.error is not None:
            raise self.error
        return self.result if self.result is not None else OcrResult()


def make_settings(db_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "test",
        "database_url": db_url,
        "line_channel_secret": SECRET,
        "line_channel_access_token": "test-token",
        "allowed_users": {HUSBAND: "夫", WIFE: "妻"},
        "liff_id": LIFF_ID,
        "line_login_channel_id": LOGIN_CHANNEL_ID,
        "sheets_spreadsheet_id": SPREADSHEET_ID,
        "google_application_credentials": "/config/sa.json",
        "sheets_allowed_share_emails": frozenset({OWNER_EMAIL, "wife@example.com"}),
    }
    values.update(overrides)
    return Settings(**values)


@dataclass
class Env:
    deps: Deps
    line: FakeLine
    clock: FakeClock
    client: httpx.AsyncClient
    verifier: FakeVerifier
    sheets: FakeSheets
    ocr: FakeReader
    _seq: int = 0

    @property
    def engine(self) -> Engine:
        return self.deps.engine

    def set_settings(self, **overrides: Any) -> None:
        """設定の一部を差し替える (LIFF 未設定などを試すため)。"""
        self.deps = replace(self.deps, settings=replace(self.deps.settings, **overrides))
        self.client._transport.app.state.deps = self.deps  # type: ignore[attr-defined]

    def set_deps(self, **overrides: Any) -> None:
        """Deps の一部を差し替える (写真の読み取りを無効にするなど)。"""
        self.deps = replace(self.deps, **overrides)
        self.client._transport.app.state.deps = self.deps  # type: ignore[attr-defined]

    def next_id(self) -> str:
        self._seq += 1
        return f"01JTEST{self._seq:019d}"

    def event(self, kind: str = "message", user: str = HUSBAND, **body: Any) -> dict[str, Any]:
        eid = body.pop("webhook_event_id", None) or self.next_id()
        ev: dict[str, Any] = {
            "type": kind,
            "webhookEventId": eid,
            "timestamp": int(self.clock().timestamp() * 1000),
            "mode": "active",
            "source": {"type": "user", "userId": user},
            "replyToken": f"rt-{eid}",
            "deliveryContext": {"isRedelivery": body.pop("redelivery", False)},
        }
        ev.update(body)
        return ev

    def text_event(self, body: str, **kw: Any) -> dict[str, Any]:
        return self.event(message={"type": "text", "id": self.next_id(), "text": body}, **kw)

    def postback_event(self, data: str, **kw: Any) -> dict[str, Any]:
        return self.event("postback", postback={"data": data}, **kw)

    async def post(self, *events: dict[str, Any], sign: str | None = None) -> httpx.Response:
        body = json.dumps({"destination": "Uxxx", "events": list(events)}).encode()
        sig = sign if sign is not None else signature(body, SECRET)
        return await self.client.post("/api/line/webhook", content=body, headers={"X-Line-Signature": sig})

    async def send(self, body: str, **kw: Any) -> list[dict[str, Any]]:
        """テキストを送り、返ってきた reply のメッセージを返す (返事が無ければ空)。"""
        before = len(self.line.replies)
        res = await self.post(self.text_event(body, **kw))
        assert res.status_code == 200
        new = self.line.replies[before:]
        return new[0][1] if new else []


@pytest.fixture
async def env(db_url: str) -> AsyncIterator[Env]:
    settings = make_settings(db_url)
    line = FakeLine()
    clock = FakeClock()
    verifier = FakeVerifier()
    sheets = FakeSheets()
    ocr = FakeReader()
    deps = await open_deps(settings, line, clock, verifier, sheets, ocr)
    app = create_app(settings, line, clock, verifier, sheets, ocr)
    app.state.deps = deps
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield Env(deps=deps, line=line, clock=clock, client=client, verifier=verifier, sheets=sheets, ocr=ocr)
    await close_deps(deps)
