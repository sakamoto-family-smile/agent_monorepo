"""写真の読み取り (PR5): 画像の整え・返答の読み取り・webhook → push・下書きの API・期限切れ。"""
from __future__ import annotations

import io
import json
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from PIL import Image

from app.config import Settings
from app.db.tables import ocr_drafts
from app.line.api import MAX_MESSAGES
from app.ocr import reader, service, store
from app.ocr.image import MAX_EDGE, ImageError, prepare_image
from app.ocr.reader import OcrError, OcrResult, Person, parse_output
from app.scheduler import daily_maintenance

from conftest import HUSBAND, LIFF_ID, STRANGER, WIFE, Env, add, auth


def jpeg(width: int = 2400, height: int = 1600, exif: bool = False) -> bytes:
    img = Image.new("RGB", (width, height), "white")
    out = io.BytesIO()
    kwargs: dict[str, Any] = {}
    if exif:
        data = Image.Exif()
        data[0x0112] = 6  # 右に 90 度回して見る
        data[0x8825] = {1: "N", 2: (35.0, 39.0, 0.0)}  # 位置情報
        kwargs["exif"] = data
    img.save(out, format="JPEG", **kwargs)
    return out.getvalue()


SENDER = Person(role="sender", name="山田 太郎", kana="やまだ たろう", postal_code="100-0001", address1="東京都千代田区千代田1-1", note="連名: 花子")
RECIPIENT = Person(role="recipient", name="坂本 一郎", address1="神奈川県藤沢市1-2-3")


# ── 画像 ─────────────────────────────────────────────────────────────


def test_prepare_image_shrinks_rotates_and_drops_exif() -> None:
    out = prepare_image(jpeg(exif=True))
    with Image.open(io.BytesIO(out)) as img:
        assert img.format == "JPEG"
        assert max(img.size) == MAX_EDGE
        # EXIF の向き (6) に合わせて縦長になる
        assert img.height > img.width
        assert not img.getexif()


def test_prepare_image_keeps_small_png() -> None:
    img = Image.new("RGBA", (300, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    with Image.open(io.BytesIO(prepare_image(buf.getvalue()))) as out:
        assert out.size == (300, 200)


@pytest.mark.parametrize("data", [b"", b"not an image", b"\x89PNG\r\n\x1a\n broken"])
def test_prepare_image_rejects_garbage(data: bytes) -> None:
    with pytest.raises(ImageError):
        prepare_image(data)


def test_prepare_image_rejects_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.ocr.image.MAX_BYTES", 10)
    with pytest.raises(ImageError):
        prepare_image(jpeg(20, 20))


def test_prepare_image_rejects_too_many_pixels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.ocr.image.MAX_PIXELS", 100)
    with pytest.raises(ImageError):
        prepare_image(jpeg(20, 20))


# ── 返答の読み取り ───────────────────────────────────────────────────


def test_parse_output_orders_sender_first_and_builds_note() -> None:
    result = parse_output(
        {
            "people": [
                {"role": "recipient", "name": "坂本 一郎", "address1": "神奈川県藤沢市1-2-3"},
                {
                    "role": "sender",
                    "name": " 山田  太郎 ",
                    "kana": "やまだ たろう",
                    "joint_names": "花子・一郎",
                    "postal_code": "100-0001",
                    "address1": "東京都千代田区千代田1-1",
                    "address2": "",
                },
                {"role": "card", "name": "佐藤 次郎", "organization": "株式会社サンプル 営業部", "address1": "大阪府"},
            ]
        }
    )
    assert [p.role for p in result.people] == ["sender", "card", "recipient"]
    sender = result.people[0]
    assert sender.name == "山田 太郎"
    assert sender.note == "連名: 花子・一郎"
    assert result.people[1].note == "株式会社サンプル 営業部"
    assert sender.label == "山田 太郎（差出人）"


def test_parse_output_drops_empty_and_bad_items() -> None:
    result = parse_output(
        {"people": [{"role": "sender", "name": "", "address1": ""}, "x", {"role": "evil", "name": 3, "address1": "東京都"}]}
    )
    assert result.people == (Person(role="unknown", address1="東京都"),)
    assert result.people[0].label == "（名前なし）"


def test_parse_output_limits_people_and_length() -> None:
    many = [{"role": "sender", "name": "あ" * 500, "address1": "東京都"} for _ in range(9)]
    result = parse_output({"people": many})
    assert len(result.people) == reader.MAX_PEOPLE
    assert len(result.people[0].name) == reader.MAX_TEXT


@pytest.mark.parametrize("data", [None, [], {"people": "x"}, {"other": []}])
def test_parse_output_rejects_shape(data: Any) -> None:
    with pytest.raises(OcrError):
        parse_output(data)


def test_claude_env_direct_and_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth")
    direct = reader.claude_env(Settings())
    assert direct["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"
    assert direct["ANTHROPIC_API_KEY"] == ""
    assert "ANTHROPIC_BASE_URL" not in direct
    assert reader.claude_settings(Settings()) is None

    gw = Settings(llm_gateway_url="http://litellm:4000", llm_gateway_key="sk-roster")
    env = reader.claude_env(gw)
    assert env["ANTHROPIC_BASE_URL"] == "http://litellm:4000"
    headers = env["ANTHROPIC_CUSTOM_HEADERS"].split("\n")
    assert "x-litellm-api-key: Bearer sk-roster" in headers
    assert "x-litellm-disable-callbacks: langfuse_otel" in headers
    assert "x-litellm-enable-message-redaction: true" in headers
    assert json.loads(reader.claude_settings(gw) or "") == {"modelOverrides": {"claude-sonnet-5-5": "roster-ocr"}}

    with pytest.raises(OcrError):
        reader.claude_env(Settings(llm_gateway_url="http://litellm:4000"))


def test_user_message_carries_image() -> None:
    msg = reader.user_message(b"abc")
    image, prompt = msg["message"]["content"]
    assert image["source"] == {"type": "base64", "media_type": "image/jpeg", "data": "YWJj"}
    assert prompt["type"] == "text"


def test_settings_from_env_reads_ocr() -> None:
    s = Settings.from_env(
        {"OCR_ENABLED": "true", "LLM_GATEWAY_URL": "http://litellm:4000/", "LLM_GATEWAY_KEY": "k", "OCR_TIMEOUT_SECONDS": "60"}
    )
    assert s.ocr_enabled and s.llm_gateway_url == "http://litellm:4000"
    assert s.ocr_timeout_seconds == 60
    assert s.ocr_gateway_model == "roster-ocr"
    assert not Settings.from_env({}).ocr_enabled


async def test_claude_reader_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    r = reader.ClaudeCardReader(Settings(ocr_timeout_seconds=10))

    async def slow(image: bytes) -> OcrResult:
        await asyncio.sleep(1)
        return OcrResult()

    monkeypatch.setattr(r, "_query", slow)
    monkeypatch.setattr(r, "_settings", Settings(ocr_timeout_seconds=0))
    with pytest.raises(OcrError, match="timeout"):
        await r.read(b"x")


# ── webhook → 読み取り → push ────────────────────────────────────────


def image_event(env: Env, message_id: str = "468789577898262530", user: str = HUSBAND, **message: Any) -> dict[str, Any]:
    return env.event(
        message={"type": "image", "id": message_id, "contentProvider": {"type": "line"}, **message}, user=user
    )


async def test_photo_replies_then_pushes_form_links(env: Env) -> None:
    env.line.contents["468789577898262530"] = jpeg()
    env.ocr.result = OcrResult(people=(SENDER, RECIPIENT))
    res = await env.post(image_event(env))
    assert res.status_code == 200
    assert "読み取っています" in env.line.last_text()
    assert len(env.ocr.images) == 1
    # 送る画像は縮めた JPEG
    with Image.open(io.BytesIO(env.ocr.images[0])) as img:
        assert max(img.size) == MAX_EDGE

    to, messages = env.line.pushes[-1]
    assert to == HUSBAND
    assert "2 人を読み取りました" in messages[0]["text"]
    assert "山田 太郎（差出人）" in messages[0]["text"]
    buttons = messages[1]["contents"]["body"]["contents"]
    with env.engine.connect() as conn:
        draft_id = conn.execute(sa.select(ocr_drafts.c.id)).scalar_one()
    assert [b["action"]["uri"] for b in buttons] == [
        f"https://liff.line.me/{LIFF_ID}?ocr={draft_id}&p=0",
        f"https://liff.line.me/{LIFF_ID}?ocr={draft_id}&p=1",
    ]
    assert len(messages) <= MAX_MESSAGES


async def test_photo_from_image_set_replies_once(env: Env) -> None:
    env.line.contents["1"] = env.line.contents["2"] = jpeg(100, 100)
    await env.post(image_event(env, "1", imageSet={"id": "s", "index": 1, "total": 2}))
    await env.post(image_event(env, "2", imageSet={"id": "s", "index": 2, "total": 2}))
    assert len(env.line.replies) == 1
    assert len(env.line.pushes) == 2


async def test_photo_with_nobody_found(env: Env) -> None:
    env.line.contents["1"] = jpeg(100, 100)
    await env.post(image_event(env, "1"))
    assert "見つけられませんでした" in env.line.pushes[-1][1][0]["text"]
    with env.engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(ocr_drafts)).scalar_one() == 1


@pytest.mark.parametrize(
    ("content", "error", "expected"),
    [
        (b"not an image", None, "写真として読めませんでした"),
        (None, None, "読み取れませんでした"),  # LINE から取り出せない
        (b"IMG", OcrError("timeout"), "読み取れませんでした"),
        (b"IMG", RuntimeError("boom"), "読み取れませんでした"),
    ],
)
async def test_photo_failures_push_message(env: Env, content: bytes | None, error: Exception | None, expected: str) -> None:
    if content is not None:
        env.line.contents["1"] = jpeg(50, 50) if content == b"IMG" else content
    env.ocr.error = error
    await env.post(image_event(env, "1"))
    assert expected in env.line.pushes[-1][1][0]["text"]


async def test_photo_too_large(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "MAX_BYTES", 10)
    env.line.contents["1"] = jpeg(50, 50)
    await env.post(image_event(env, "1"))
    assert "大きすぎます" in env.line.pushes[-1][1][0]["text"]


async def test_photo_with_bad_message_id(env: Env) -> None:
    await env.post(image_event(env, "../../etc"))
    assert env.ocr.images == []
    assert "読み取れませんでした" in env.line.pushes[-1][1][0]["text"]


async def test_photo_when_ocr_disabled(env: Env) -> None:
    env.set_deps(ocr=None)
    await env.post(image_event(env, "1"))
    assert "設定されていません" in env.line.last_text()
    assert env.line.pushes == []


async def test_photo_from_stranger_is_ignored(env: Env) -> None:
    env.line.contents["1"] = jpeg(50, 50)
    await env.post(image_event(env, "1", user=STRANGER))
    assert env.line.replies == [] and env.line.pushes == []
    assert env.ocr.images == []


async def test_push_failure_is_swallowed(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    async def broken(to: str, messages: list[dict[str, Any]]) -> None:
        raise RuntimeError("push failed")

    env.line.push = broken  # type: ignore[method-assign]
    env.line.contents["1"] = jpeg(50, 50)
    res = await env.post(image_event(env, "1"))
    assert res.status_code == 200
    assert "ocr: push failed" in caplog.text


def test_result_messages_without_liff() -> None:
    messages = service.result_messages(3, (SENDER,), None)
    assert len(messages) == 1
    assert "LIFF_ID" in messages[0]["text"]


# ── 下書きの API・期限切れ ────────────────────────────────────────────


def save_draft(env: Env, people: tuple[Person, ...] = (SENDER, RECIPIENT), by: str = WIFE) -> int:
    with env.engine.begin() as conn:
        return store.save(conn, people, by, env.clock())


async def test_get_draft(env: Env) -> None:
    draft_id = save_draft(env)
    res = await env.client.get(f"/api/liff/ocr/{draft_id}", headers=auth())
    assert res.status_code == 200
    body = res.json()
    assert body["draft"]["created_by"] == "妻"
    assert body["people"][0] == {**SENDER.to_json(), "label": "山田 太郎（差出人）"}
    assert len(body["people"]) == 2


async def test_get_draft_requires_allowed_user(env: Env) -> None:
    draft_id = save_draft(env)
    assert (await env.client.get(f"/api/liff/ocr/{draft_id}")).status_code == 401
    assert (await env.client.get(f"/api/liff/ocr/{draft_id}", headers=auth("token-stranger"))).status_code == 403


async def test_get_draft_not_found_and_expired(env: Env) -> None:
    assert (await env.client.get("/api/liff/ocr/999", headers=auth())).status_code == 404
    draft_id = save_draft(env)
    env.clock.advance(hours=25)
    res = await env.client.get(f"/api/liff/ocr/{draft_id}", headers=auth())
    assert res.status_code == 410
    assert "期限" in res.json()["message"]


async def test_expire_old_forgets_people(env: Env) -> None:
    old = save_draft(env)
    env.clock.advance(hours=23)
    fresh = save_draft(env)
    env.clock.advance(hours=2)
    now = env.clock()
    daily_maintenance(env.deps, now.date(), now)
    with env.engine.connect() as conn:
        rows = {r.id: r for r in conn.execute(sa.select(ocr_drafts))}
        assert rows[old].status == "expired" and rows[old].people is None
        assert rows[fresh].status == "ready" and rows[fresh].people
        with pytest.raises(store.DraftExpired):
            store.get(conn, old, now + timedelta(seconds=1))


async def test_saving_from_draft_uses_normal_dedupe(env: Env) -> None:
    """下書きから保存しても、通常の登録と同じく重複の判定が働く。"""
    add(env.engine, name="山田 太郎")
    body = {**{k: v for k, v in SENDER.to_json().items() if k != "role"}, "relation": "親戚"}
    res = await env.client.post("/api/liff/entries", json=body, headers=auth())
    assert res.status_code == 409
    assert res.json()["error"] == "duplicate"


async def test_form_page_has_ocr_mode(env: Env) -> None:
    res = await env.client.get("/liff/form.html")
    assert 'id="ocr"' in res.text
    assert 'api("GET", "/ocr/" + id)' in res.text
