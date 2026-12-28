"""LINE でレシートを送ってから、保存・取り消し・撮り直し・読み直し・期限切れまで。"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import config
import pytest
from models.db import Receipt, ReceiptItem
from services import database, line_reply
from services.line_client import LineImageEvent, LineTextEvent, set_line_bot_client
from services.receipts import intake, maintenance, store
from services.receipts.parse import parse_output
from services.receipts.reader import ReadError, set_receipt_reader
from sqlalchemy import select

from tests.receipt_helpers import output, photo
from tests.test_line_webhook import StubLineBotClient, _post_webhook
from tests.test_local_operation import _scheduler

pytestmark = pytest.mark.asyncio


class FakeReader:
    """読み取り結果を順に返す。None はレシートでない写真、例外はそのまま投げる。"""

    def __init__(self) -> None:
        self.results: list = []
        self.before_return = None

    async def read(self, image: bytes):
        result = self.results.pop(0) if self.results else output()
        if self.before_return:
            await self.before_return()
        if isinstance(result, Exception):
            raise result
        return parse_output(result) if result else None


class Line(StubLineBotClient):
    async def reply_text(self, *, reply_token, text, quick_replies=(), link=None) -> None:
        self.replies.append({"type": "text", "text": text, "buttons": quick_replies})

    async def push_text(self, *, line_user_id, text, quick_replies=(), link=None) -> None:
        self.replies.append({"type": "push", "to": line_user_id, "text": text, "buttons": quick_replies})


@pytest.fixture
def line(client, monkeypatch):
    monkeypatch.setattr(config.settings, "receipt_enabled", True)
    stub = Line()
    stub.client = client
    set_line_bot_client(stub)
    yield stub
    set_line_bot_client(None)


@pytest.fixture
def reader(line):
    fake = FakeReader()
    intake._received.clear()
    set_receipt_reader(fake)
    yield fake
    set_receipt_reader(None)


async def _send(line, event) -> dict | None:
    before = len(line.replies)
    line.events_to_return = [event]
    await _post_webhook(line.client)
    return line.replies[-1] if len(line.replies) > before else None


async def _photo(line, shade: int = 200, user: str = "U_alice") -> dict | None:
    line.file_content = photo(shade=shade)
    return await _send(line, LineImageEvent("image", user, "rt", "m1"))


async def _say(line, text: str, user: str = "U_alice") -> dict | None:
    return await _send(line, LineTextEvent("text", user, "rt", text))


async def _rows() -> list[Receipt]:
    async with database.session_scope() as session:
        return list(await session.scalars(select(Receipt).order_by(Receipt.id)))


async def _items() -> list[str]:
    async with database.session_scope() as session:
        return list(await session.scalars(select(ReceiptItem.name).order_by(ReceiptItem.id)))


def _files() -> list[str]:
    return sorted(p.name for p in store.receipts_dir().glob("*.webp"))


async def test_receipt_is_saved(line, reader):
    reply = await _photo(line)
    assert reply["text"].splitlines()[0] == "みどりスーパー 12/20 400円、2品 を保存しました。"
    (row,) = await _rows()
    assert (row.status, row.total, row.purchased_on, row.read_count) == ("ok", 400, date(2026, 12, 20), 1)
    assert row.payments == [{"method": "クレジットカード", "amount": 400}]
    assert await _items() == ["牛乳", "パン"]
    assert _files() == [row.image_name]
    assert "もう保存してあります" in (await _photo(line))["text"]
    assert len(await _rows()) == 1


async def test_disabled_or_unconfigured(line, monkeypatch):
    assert "受け取れません" in (await _photo(line))["text"]
    assert "■ レシート" in (await _say(line, "/help"))["text"]
    monkeypatch.setattr(config.settings, "receipt_enabled", False)
    assert await _photo(line) is None
    assert "■ レシート" not in (await _say(line, "/help"))["text"]
    assert "消しました" not in (await _say(line, "レシート 取り消し"))["text"]
    assert not store.receipts_dir().exists()


async def test_doubtful_receipt_asks_for_another_photo(line, reader):
    reader.results = [output(total=500, payments=[])]
    reply = await _photo(line)
    assert "400円 が、レシートの合計 500円 と合いません" in reply["text"]
    assert "もう一度撮って" in reply["text"]
    # 撮り直しは、合計が違っていても同じ買い物とみなす
    reply = await _photo(line, shade=100)
    assert reply["buttons"] == ("レシート 撮り直し 2", "レシート 別の買い物 2")
    assert "新しい 1 枚に替えました" in (await _say(line, "レシート 撮り直し"))["text"]
    (row,) = await _rows()
    assert (row.status, row.duplicate_of) == ("ok", None)
    assert await _items() == ["牛乳", "パン"]
    assert _files() == [row.image_name]


async def test_not_a_receipt_or_not_an_image_leaves_nothing(line, reader):
    reader.results = [None]
    assert "レシートの写真ではない" in (await _photo(line))["text"]
    line.file_content = b"broken"
    assert "開けません" in (await _send(line, LineImageEvent("image", "U_alice", "rt", "m1")))["text"]
    assert (await _rows(), _files()) == ([], [])


async def test_separate_purchases_are_asked_one_by_one(line, reader):
    reader.results = [output(), output(time="10:00"), output(), output(time="10:00")]
    for shade in (10, 60, 110, 160):
        await _photo(line, shade=shade)
    # 番号が無いと、どちらへの答えかわからないので聞き直す
    reply = await _say(line, "レシート 撮り直し")
    assert "10:00" not in reply["text"] and reply["buttons"][0] == "レシート 撮り直し 4"
    assert len(await _rows()) == 4
    # 先に聞いた方のボタンを押しても、そのレシートへの答えになる
    reply = await _say(line, "レシート 別の買い物 3")
    assert "別の買い物として残しました" in reply["text"]
    assert reply["buttons"][0] == "レシート 撮り直し 4"
    assert [r.duplicate_of for r in await _rows()] == [None, None, None, 2]
    assert (await _say(line, "レシート 別の買い物"))["buttons"] == ()
    assert [r.duplicate_of for r in await _rows()] == [None] * 4
    assert "ありません" in (await _say(line, "レシート 撮り直し"))["text"]


async def test_same_store_and_time_with_another_total_is_not_asked(line, reader):
    other = output(total=250, items=output()["items"][:1], payments=[])
    reader.results = [output(), other]
    await _photo(line)
    assert (await _photo(line, shade=100))["buttons"][:2] == ("レシート 合っています 2", "レシート 直す 2")


async def test_cancel_removes_only_my_latest(line, reader):
    await _photo(line, shade=10)
    reader.results = [output(time="10:00"), output(time="11:00")]
    await _photo(line, shade=60)
    await _photo(line, shade=110, user="U_bob")
    assert "みどりスーパー 12/20 400円 のレシートを、写真ごと消しました" in (await _say(line, "レシート取り消し"))["text"]
    rows = await _rows()
    assert [r.purchased_time for r in rows] == ["09:05", "11:00"]
    assert _files() == sorted(r.image_name for r in rows)
    assert len(await _items()) == 4
    async with database.session_scope() as session:
        for row in await session.scalars(select(Receipt)):
            row.created_at -= timedelta(days=2)
        await session.commit()
    assert "ありません" in (await _say(line, "レシート 取り消し"))["text"]


async def test_cancel_while_reading(line, reader):
    async def cancel():
        reader.before_return = None
        await _say(line, "レシート 取り消し")

    reader.before_return = cancel
    line.file_content = photo()
    reply = await _photo(line)
    assert "消しました" in reply["text"]
    assert (await _rows(), await _items(), _files()) == ([], [], [])


async def test_unread_receipt_is_retried_and_reported(line, reader):
    reader.results = [ReadError("claude 429"), ReadError("claude 429")]
    assert "写真だけ保存しました" in (await _photo(line))["text"]
    today = datetime.now().astimezone().date()
    assert "もう受け取っています" in (await _photo(line))["text"]
    sent = len(line.replies)
    await maintenance.retry_one(today)  # 同じ日には読み直さない
    await maintenance.retry_one(today + timedelta(days=1))
    assert len(line.replies) == sent  # 続けて失敗しても、毎日は知らせない
    await maintenance.retry_one(today + timedelta(days=2))
    assert (line.replies[-1]["type"], line.replies[-1]["to"]) == ("push", "U_alice")
    assert "を保存しました" in line.replies[-1]["text"]
    assert [(r.status, r.read_count) for r in await _rows()] == [("ok", 3)]


async def test_giving_up_and_sending_again(line, reader):
    reader.results = [ReadError("x")] * 4
    await _photo(line)
    today = datetime.now().astimezone().date()
    for n in range(1, 6):
        await maintenance.retry_one(today + timedelta(days=n))
    assert "読み取れませんでした" in line.replies[-1]["text"]
    assert [(r.status, r.read_count) for r in await _rows()] == [("unread", 4)]
    assert "を保存しました" in (await _photo(line))["text"]
    (row,) = await _rows()
    assert _files() == [row.image_name]


async def test_scheduler_retries_in_the_daytime_only(line, reader):
    reader.results = [ReadError("x")]
    await _photo(line)
    tomorrow = datetime.now().astimezone() + timedelta(days=1)
    now = [tomorrow.replace(hour=8)]
    scheduler = _scheduler(now)
    await scheduler.tick()
    assert (await _rows())[0].status == "waiting"
    now[0] = tomorrow.replace(hour=9)
    await scheduler.tick()
    assert (await _rows())[0].status == "ok"


async def test_photos_expire_but_items_stay(line, reader, monkeypatch):
    await _photo(line)
    monkeypatch.setattr(config.settings, "receipt_enabled", False)  # 使うのをやめても消す
    now = datetime.now().astimezone()
    await _scheduler([now + timedelta(days=729)]).tick()
    assert len(_files()) == 1
    await _scheduler([now + timedelta(days=731)]).tick()
    assert _files() == []
    assert (await _rows())[0].image_name is None
    assert await _items() == ["牛乳", "パン"]


async def test_limits(line, reader, monkeypatch):
    monkeypatch.setattr(store, "crossed_warning", lambda _: True)
    assert "8 割を超えました" in (await _photo(line, shade=10))["text"]
    monkeypatch.setattr(config.settings, "receipt_storage_max_mb", 0)
    assert "上限に達した" in (await _photo(line, shade=60))["text"]
    monkeypatch.setattr(intake, "DAILY_LIMIT", 1)
    assert "枚まで" in (await _photo(line, shade=110))["text"]
    assert len(await _rows()) == len(_files()) == 1


async def test_slow_reading_is_pushed(line, reader, monkeypatch):
    monkeypatch.setattr(line_reply, "_REPLY_TOKEN_SEC", 0)
    assert (await _photo(line))["type"] == "push"


async def test_same_photo_twice_at_once(line, reader):
    line.file_content = photo()
    line.events_to_return = [LineImageEvent("image", "U_alice", "rt", "m1")]
    await asyncio.gather(_post_webhook(line.client), _post_webhook(line.client))
    rows = await _rows()
    assert len(rows) == 1
    assert _files() == [rows[0].image_name]
    assert rows[0].created_at.replace(tzinfo=UTC) <= datetime.now(UTC)


async def test_removed_photos_count_toward_the_daily_limit(line, reader, monkeypatch):
    monkeypatch.setattr(intake, "DAILY_LIMIT", 2)
    reader.results = [None, output()]
    assert "レシートの写真ではない" in (await _photo(line, shade=10))["text"]
    await _photo(line, shade=60)
    await _say(line, "レシート 取り消し")
    assert "1 日" in (await _photo(line, shade=110))["text"]


async def test_photos_at_once_do_not_exceed_the_daily_limit(line, reader, monkeypatch):
    monkeypatch.setattr(intake, "DAILY_LIMIT", 2)
    now = datetime.now().astimezone()

    async def take():
        async with database.session_scope() as session:
            return await intake._take_slot(session, "family", now)

    assert sorted(await asyncio.gather(*(take() for _ in range(5)))) == [False] * 3 + [True] * 2


async def test_photo_is_removed_when_the_db_fails(line, reader, monkeypatch):
    async def fail(*_):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(intake, "add_receipt", fail)
    async with database.session_scope() as session:
        line.file_content = photo()
        with pytest.raises(RuntimeError):
            await intake.receive_photo(
                LineImageEvent("image", "U_alice", "rt", "m1"),
                household_id="family",
                session=session,
                line_client=line,
            )
    assert _files() == []


async def test_unread_photos_can_be_removed(line, reader):
    await _photo(line, shade=10)
    await _photo(line, shade=60)
    async with database.session_scope() as session:
        row = await session.get(Receipt, 1)
        row.status, row.created_at = "unread", datetime.now(UTC) - timedelta(days=9)
        await session.commit()
    assert "ありません" in (await _say(line, "レシート 読めない写真を消す", user="U_bob"))["text"]
    assert "1 枚消しました" in (await _say(line, "レシート 読めない写真を消す"))["text"]
    (left,) = await _rows()
    assert (left.id, _files()) == (2, [left.image_name])
