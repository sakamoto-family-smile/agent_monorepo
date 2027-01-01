"""レシートの部品 (写真の縮小・保管と容量・読み取り結果の確かめ・Claude の呼び出し)。"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import config
import pytest
from PIL import Image
from services.analyst.claude_plan import ClaudePlan
from services.receipts import image, reader, store
from services.receipts.image import ImageError, shrink
from services.receipts.parse import OutputError, clean, parse_output, problems
from services.receipts.reader import ClaudeReceiptReader, ReadError

from tests.receipt_helpers import output, photo
from tests.test_claude_plan import _result

TODAY = date(2026, 12, 28)
OFFSITE = Path(__file__).parent.parent / "scripts" / "offsite_backup.sh"


# ── 写真 ──


def test_photo_is_shrunk_and_loses_its_location():
    exif = Image.Exif()
    exif[0x0112] = 6  # 横向きに撮った写真
    exif.get_ifd(0x8825)[1] = "N"  # GPS
    data = photo(size=(4000, 3000), exif=exif)
    small = shrink(data)
    with Image.open(io.BytesIO(small)) as img:
        assert (img.format, img.size) == ("WEBP", (1176, 1568))
        assert not img.getexif()
    assert len(small) < len(data)


@pytest.mark.parametrize("data", [b"", b"not an image", b"\xff\xd8\xff\xe0broken"])
def test_broken_photo_is_refused(data):
    with pytest.raises(ImageError):
        shrink(data)


def test_too_large_photo_is_refused(monkeypatch):
    gif = io.BytesIO()
    Image.new("L", (10, 10)).save(gif, format="GIF")
    with pytest.raises(ImageError):
        shrink(gif.getvalue())
    monkeypatch.setitem(image.MAX_PIXELS, "JPEG", 99)
    with pytest.raises(ImageError):
        shrink(photo(size=(10, 10)))
    monkeypatch.setattr(image, "MAX_BYTES", 10)
    with pytest.raises(ImageError):
        shrink(photo())


# ── 保管 ──


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(config.settings, "receipt_storage_max_mb", 1)
    return tmp_path


def test_store_is_private_and_remembers_what_was_deleted(data_dir):
    name = store.save(b"photo", "ab" * 32)
    path = data_dir / "receipts" / name
    assert (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert (store.load(name), store.used_bytes()) == (b"photo", 5)
    store.discard(name)
    assert not path.exists()
    assert (path.parent / "deleted.txt").read_text() == f"{name}\n"


def test_store_stops_at_the_limit_without_deleting(data_dir, monkeypatch):
    first = store.save(b"x" * (store.MB // 2), "a" * 64)
    assert not store.crossed_warning(store.MB // 2)
    second = b"x" * (store.MB * 2 // 5)
    store.save(second, "b" * 64)
    assert store.crossed_warning(len(second))
    store.save(b"x", "c" * 64)
    assert not store.crossed_warning(1)  # 知らせるのは、またいだ 1 回だけ
    with pytest.raises(store.StorageFullError, match="limit"):
        store.save(second, "d" * 64)
    assert store.load(first)

    monkeypatch.setattr(store, "MIN_FREE_BYTES", shutil.disk_usage(data_dir).total * 2)
    with pytest.raises(store.StorageFullError, match="disk"):
        store.save(b"x", "e" * 64)


def test_only_old_photos_are_discarded(data_dir):
    name = store.save(b"x", "a" * 64)
    now = datetime.now(UTC)
    assert store.discard_before(now - timedelta(days=1)) == 0
    assert store.discard_before(now + timedelta(seconds=1)) == 1
    assert not (store.receipts_dir() / name).exists()


def test_offsite_copy_follows_deletions(tmp_path):
    data, ssd = tmp_path / "data", tmp_path / "ssd" / "lifeplanner"
    (data / "backup").mkdir(parents=True)
    (data / "receipts").mkdir()
    ssd.parent.mkdir()
    kept, gone = (f"20261228T00000000000{n}_abcdefabcdef.webp" for n in (1, 2))
    for name in (kept, gone):
        (data / "receipts" / name).write_bytes(b"x")

    def run(**extra):
        env = {**os.environ, "LIFEPLANNER_LOCAL_DATA_DIR": str(data), "LIFEPLANNER_OFFSITE_DIR": str(ssd), **extra}
        subprocess.run([str(OFFSITE), "copy"], env=env, check=True, capture_output=True)

    run()
    assert {p.name for p in (ssd / "receipts").iterdir()} == {kept, gone}
    (ssd / "other.txt").write_text("消してはいけない")
    (data / "receipts" / gone).unlink()
    (data / "receipts" / "deleted.txt").write_text(f"../other.txt\n\n{gone}\n")
    run(DRY_RUN="1")
    assert (ssd / "receipts" / gone).exists()
    run()
    assert {p.name for p in (ssd / "receipts").iterdir()} == {kept}
    assert (ssd / "other.txt").exists()


# ── 読み取り結果 ──


def test_good_output_has_no_problems():
    read = parse_output(output())
    assert problems(read, TODAY) == ()
    assert (read.store, read.purchased_on, read.purchased_time) == ("みどりスーパー", date(2026, 12, 20), "09:05")
    assert [(i.name, i.amount, i.discount, i.category) for i in read.items] == [
        ("牛乳", 250, 0, "食費"), ("パン", 180, 30, "食費")
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"total": 401}, "合いません"),
        ({"total": None}, "合計が読めません"),
        ({"is_cut_off": True}, "写っていない"),
        ({"store": ""}, "店の名前"),
        ({"date": "2026-02-30"}, "日付が読めません"),
        ({"date": "2027-01-01"}, "正しくない"),
        ({"date": "2020-01-01"}, "正しくない"),
        ({"items": []}, "品目が載っていない"),
        ({"items": [], "is_cut_off": True}, "品目が読めません"),
        ({"payments": [{"method": "現金", "amount": 100}]}, "支払いの合計"),
    ],
)
def test_doubtful_output_is_reported(change, expected):
    assert expected in " ".join(problems(parse_output(output(**change)), TODAY))


def test_output_is_not_trusted():
    odd = {"name": "", "amount": 400, "quantity": -1, "discount": 0, "tax_rate": 99, "category": "株", "detail": "x"}
    item = parse_output(output(items=[odd])).items[0]
    assert (item.name, item.quantity, item.tax_rate, item.category, item.detail) == ("(品名なし)", 1, None, "未分類", "")
    assert parse_output({"is_receipt": False}) is None
    for broken in ([], {}, output(items="x"), output(items=[{"name": "a", "amount": "1"}]), output(payments=[{}])):
        with pytest.raises(OutputError):
            parse_output(broken)


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("VISA ****1234", "VISA"),
        ("会員 1234-5678-9012", "会員"),
        ("みどり 03(1234)5678", "みどり"),
        ("みどり (03)1234.5678", "みどり"),
        ("会員 1234/5678/9012", "会員"),
        ("会員 1234ー5678・9012", "会員"),
        ("会員 1234 – 5678 – 9012", "会員"),
        ("会員 1234\u200b5678\u00ad9012", "会員"),
        ("VISA xxxx-1234", "VISA"),
        ("VISA ●●●●1234", "VISA"),
        ("Tシャツ XXXL", "Tシャツ XXXL"),
        ("ﾎﾟﾃﾄﾁｯﾌﾟｽ 60g", "ポテトチップス 60g"),
        ("コーラ 500ml 24本", "コーラ 500ml 24本"),
    ],
)
def test_long_numbers_are_removed(raw, kept):
    assert clean(raw) == kept


# ── Claude の呼び出し ──


@pytest.fixture
def ask(monkeypatch):
    async def _ask(*messages, on_call=None):
        seen = {}

        async def fake(*, prompt, options):
            seen["options"], seen["prompt"] = options, [m async for m in prompt]
            for m in messages:
                if isinstance(m, Exception):
                    raise m
                yield m

        monkeypatch.setattr(reader, "query", fake)
        plan = ClaudePlan("http://gw", "sk-key", "oauth-token", reader.ALIAS, on_call)
        return await ClaudeReceiptReader(plan).read(b"webp"), seen

    return _ask


@pytest.mark.asyncio
async def test_reader_sends_one_photo_and_no_tools(ask):
    events = []
    read, seen = await ask(_result(structured_output=output()), on_call=events.append)
    assert read.total == 400
    assert events[0]["model"] == reader.ALIAS
    content = seen["prompt"][0]["message"]["content"]
    assert [c["type"] for c in content] == ["image", "text"]
    assert content[0]["source"]["media_type"] == "image/webp"
    options = seen["options"]
    assert (options.tools, options.setting_sources) == ([], [])
    assert "no-session-persistence" in options.extra_args
    read, _ = await ask(_result(json.dumps(output(), ensure_ascii=False)))
    assert read.total == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "messages",
    [
        (),
        (RuntimeError("牛乳 250円"),),
        (_result("牛乳 250円", is_error=True, api_error_status=429),),
        (_result("牛乳 250円"),),
        (_result(structured_output={"is_receipt": "牛乳 250円"}),),
    ],
)
async def test_reader_failure_hides_the_contents(ask, messages):
    with pytest.raises(ReadError) as e:
        await ask(*messages)
    assert "牛乳" not in str(e.value)
    assert e.value.__cause__ is None


@pytest.mark.parametrize(
    ("change", "tax"),
    [
        ({"tax_printed": 32, "total": 432}, 32),  # カッコ書きの外税
        ({"tax_printed": 29}, 0),  # 内税
        ({"tax_printed": 32, "total": 500}, 0),  # 足しても合わなければ、そのまま要確認にする
        ({"tax_added": 32, "tax_printed": 32, "total": 432}, 32),
        ({"tax_printed": None}, 0),
    ],
)
def test_printed_tax_is_added_only_when_it_explains_the_total(change, tax):
    assert parse_output(output(payments=[], **change)).tax == tax
