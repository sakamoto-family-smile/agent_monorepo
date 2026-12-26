"""CSV の取り込みと、ME との突き合わせ (PROPOSAL-0022 §4.4.1)。"""

from __future__ import annotations

from datetime import date

import config
import pytest
import pytest_asyncio
from agents.csv_importer import parse_bytes
from models.db import ImportBatch, Transaction
from repositories.transaction import list_transactions
from services import import_archive, import_service
from services.import_service import Period, confirm_held, import_csv, period_from_name
from services.import_text import format_outcome, is_confirm_text
from services.summary import compute_summary
from sqlalchemy import select
from utils.encoding import detect_encoding

from tests.fixtures.build_sample_csv import build_csv

HH = "family"
APRIL = "収入・支出詳細_2026-04-01_2026-04-30.csv"
YEAR = "収入・支出詳細_2026.csv"
START, END = date(2026, 4, 1), date(2026, 4, 30)


def _row(source_id: str, amount: int = -100, **overrides: str) -> dict[str, str]:
    base = {
        "計算対象": "1",
        "日付": "2026/04/10",
        "内容": "店",
        "金額（円）": str(amount),
        "保有金融機関": "テスト銀行",
        "大項目": "食費",
        "中項目": "食料品",
        "メモ": "",
        "振替": "0",
        "ID": source_id,
    }
    return base | overrides


def _rows(count: int) -> list[dict[str, str]]:
    return [_row(f"id-{i}") for i in range(count)]


@pytest_asyncio.fixture
async def session(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "data_dir", str(tmp_path))
    return db_session


async def _import(session, rows, name: str = APRIL):
    return await import_csv(session, HH, build_csv(rows), file_name=name, source="test")


async def _expense(session) -> int:
    return int((await compute_summary(session, HH, start=START, end=END)).total_expense)


async def _batches(session) -> list[ImportBatch]:
    return list(await session.scalars(select(ImportBatch).order_by(ImportBatch.id)))


# ---- 突き合わせ ----


async def test_all_rows_are_kept_but_only_counted_rows_are_summed(session):
    outcome = await _import(
        session, [_row("a"), _row("b", 振替="1"), _row("c", 計算対象="0")]
    )
    assert (outcome.status, outcome.inserted) == ("applied", 3)
    assert len(list(await session.scalars(select(Transaction)))) == 3
    assert await _expense(session) == 100


async def test_edits_and_deletions_in_me_are_reflected(session):
    await _import(session, [_row("a"), _row("b"), _row("c")])
    outcome = await _import(session, [_row("a", -300), _row("c"), _row("d")])
    assert (outcome.inserted, outcome.updated, outcome.unchanged, outcome.removed) == (1, 1, 1, 1)
    assert await _expense(session) == 500

    removed = await session.scalar(select(Transaction).where(Transaction.source_id == "b"))
    assert removed.removed_at is not None  # 物理削除はしない
    _, total = await list_transactions(session, HH, exclude_transfers=False)
    assert total == 3


async def test_row_changed_to_transfer_leaves_the_sum(session):
    await _import(session, [_row("a"), _row("b")])
    outcome = await _import(session, [_row("a"), _row("b", 振替="1")])
    assert outcome.updated == 1
    assert await _expense(session) == 100


async def test_removed_row_can_come_back(session):
    await _import(session, [_row("a"), _row("b")])
    await _import(session, [_row("a")])
    assert await _expense(session) == 100
    # 1 回目と同じ中身でも、間に別の CSV があるので取り込み済みとはみなさない
    outcome = await _import(session, [_row("a"), _row("b")])
    assert (outcome.status, outcome.updated) == ("applied", 1)
    assert await _expense(session) == 200


async def test_other_months_are_not_touched(session):
    await _import(session, [_row("mar", 日付="2026/03/31")], "x_2026-03-01_2026-03-31.csv")
    outcome = await _import(session, [_row("a")])
    assert outcome.removed == 0


async def test_same_file_is_imported_once(session):
    await _import(session, [_row("a")])
    outcome = await _import(session, [_row("a")])
    assert outcome.status == "duplicate"
    assert len(await _batches(session)) == 1
    assert len(list(import_archive.archive_dir().iterdir())) == 1


async def test_failed_import_leaves_nothing(session, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("db error")

    monkeypatch.setattr(import_service, "upsert_transactions", broken)
    with pytest.raises(RuntimeError):
        await _import(session, [_row("a")])
    assert await _batches(session) == []
    assert list(import_archive.archive_dir().iterdir()) == []


# ---- 消えたと言い切れないとき ----


@pytest.mark.parametrize(
    "name", ["mf.csv", "x_2026-04-30_2026-04-01.csv", "x_2026-04-01_2026-04-05.csv"]
)
async def test_unknown_or_wrong_period_never_removes(session, name):
    await _import(session, [_row("a"), _row("b")])
    outcome = await _import(session, [_row("a", -300)], name)
    assert (outcome.period, outcome.updated, outcome.removed) == (None, 1, 0)
    assert "期間がわからない" in format_outcome(outcome)


async def test_unreadable_row_never_removes(session):
    await _import(session, [_row("a"), _row("b")])
    outcome = await _import(session, [_row("a"), _row("b", 日付="??")])
    assert (outcome.parsed.skipped_invalid, outcome.removed) == (1, 0)
    assert "読めない行が 1 件" in format_outcome(outcome)


# ---- 保留と確定 ----


@pytest.mark.parametrize(
    ("before", "after", "status"),
    [
        (6, 1, "applied"),  # 割合は大きいが 5 件
        (30, 24, "applied"),  # 6 件だがちょうど 20%
        (29, 23, "held"),  # 6 件で 20% を超える
    ],
)
async def test_hold_threshold(session, before, after, status):
    await _import(session, _rows(before))
    outcome = await _import(session, _rows(after))
    assert outcome.status == status


async def test_held_import_changes_nothing_until_confirmed(session):
    await _import(session, _rows(10))
    held = await _import(session, [*_rows(2), _row("new")])
    assert (held.status, held.removed) == ("held", 8)
    assert await _expense(session) == 1000

    outcome = await confirm_held(session, HH)
    assert (outcome.status, outcome.inserted, outcome.removed) == ("applied", 1, 8)
    assert await _expense(session) == 300
    assert await confirm_held(session, HH) is None
    assert [b.status for b in await _batches(session)] == ["applied", "applied"]


async def test_newer_csv_of_the_same_period_discards_the_held_one(session):
    await _import(session, _rows(10))
    await _import(session, _rows(2))
    await _import(session, _rows(11))
    assert await confirm_held(session, HH) is None
    assert [b.status for b in await _batches(session)] == ["applied", "discarded", "applied"]


async def test_csv_of_another_month_keeps_the_held_one(session):
    await _import(session, _rows(10))
    await _import(session, _rows(2))
    await _import(session, [_row("may", 日付="2026/05/01")], "x_2026-05-01_2026-05-31.csv")
    assert (await confirm_held(session, HH)).removed == 8


async def test_confirm_refuses_a_changed_or_missing_original(session):
    await _import(session, _rows(10))
    await _import(session, _rows(2))
    path = import_archive.archive_dir() / (await _batches(session))[1].archive_name
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="壊れています"):
        await confirm_held(session, HH)
    path.unlink()
    with pytest.raises(ValueError, match="見つかりません"):
        await confirm_held(session, HH)


# ---- 原本・ID・文字コード ----


async def test_original_is_archived_privately(session):
    await _import(session, [_row("a")])
    batch = (await _batches(session))[0]
    path = import_archive.archive_dir() / batch.archive_name
    assert path.read_bytes() == build_csv([_row("a")])
    assert path.stat().st_mode & 0o077 == 0
    assert (batch.period_from, batch.period_to, batch.row_count) == (START, END, 1)


async def test_rows_without_id_are_not_duplicated(session):
    await _import(session, [_row(""), _row("")])
    outcome = await _import(session, [_row(""), _row(""), _row("", -500)])
    assert (outcome.inserted, outcome.unchanged, outcome.removed) == (1, 2, 0)


async def test_many_rows_are_matched_in_chunks(session):
    await _import(session, _rows(1200))
    outcome = await _import(session, [*_rows(1200), _row("x")])
    assert (outcome.inserted, outcome.unchanged) == (1, 1200)


def test_encoding_sample_may_end_in_the_middle_of_a_character():
    for shift in range(2):
        data = b"a" * shift + "家計簿の明細です\n".encode("cp932") * 1000
        assert detect_encoding(data) == "cp932"


def test_values_never_appear_in_errors_or_logs(caplog):
    with pytest.raises(ValueError) as e:
        parse_bytes("1,2026/04/01,秘密の店,-100\n".encode("cp932"))
    assert "秘密" not in str(e.value)
    parse_bytes(build_csv([_row("a", 日付="秘密の日付")]))
    assert "Skipping invalid" in caplog.text
    assert "秘密" not in caplog.text


def test_too_large_csv_is_refused(monkeypatch):
    monkeypatch.setattr(import_service, "MAX_CSV_BYTES", 10)
    with pytest.raises(ValueError, match="大きすぎます"):
        import_service._parse(b"x" * 11, "a.csv")


# ---- 期間と文 ----


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (APRIL, Period(START, END)),
        ("収入・支出詳細_2026-04-01_2026-04-30 (1).csv", Period(START, END)),
        ("収入・支出詳細_2026-13-01_2026-13-30.csv", None),
        ("収入・支出詳細_2026.csv", Period(date(2026, 1, 1), date(2026, 12, 31))),
        ("収入・支出詳細_2026 (1).csv", Period(date(2026, 1, 1), date(2026, 12, 31))),
        ("収入・支出詳細_2026-04.csv", None),
        ("収入・支出詳細_20260401.csv", None),
        ("収入・支出詳細_0000.csv", None),
        ("mf.csv", None),
    ],
)
def test_period_from_name(name, expected):
    assert period_from_name(name) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("取り込み 確定", True), ("取込確定", True), ("取り込みを確定したい", False), ("確定", False)],
)
def test_confirm_text(text, expected):
    assert is_confirm_text(text) is expected


async def test_texts(session):
    first = await _import(session, _rows(10))
    assert format_outcome(first) == "2026年4月分を取り込みました。新規 10・更新 0・取り消し 0"
    assert "取り込み済み" in format_outcome(await _import(session, _rows(10)))
    assert "取り込み 確定" in format_outcome(await _import(session, _rows(1)))
    half = await _import(session, [_row("z", 日付="2026/05/01")], "x_2026-05-01_2026-05-15.csv")
    assert format_outcome(half).startswith("2026/05/01〜2026/05/15 分を取り込みました")


def _year_rows(per_month: int = 10, months: int = 12) -> list[dict[str, str]]:
    return [
        _row(f"{month}-{i}", 日付=f"2026/{month:02d}/10")
        for month in range(1, months + 1)
        for i in range(per_month)
    ]


async def test_year_csv_removes_rows_deleted_in_me(session):
    await _import(session, _rows(3))
    outcome = await _import(session, _rows(2), YEAR)
    assert (outcome.status, outcome.removed) == ("applied", 1)
    assert format_outcome(outcome) == "2026年分を取り込みました。新規 0・更新 0・取り消し 1"


async def test_year_csv_missing_a_whole_month_is_held(session):
    """1 年の 20% に満たなくても、丸ごと欠けた月があれば止める。"""
    await _import(session, _year_rows(), YEAR)
    outcome = await _import(session, _year_rows(months=11), YEAR)
    assert (outcome.status, outcome.removed) == ("held", 10)


async def test_year_csv_with_a_few_removals_in_each_month_is_applied(session):
    await _import(session, _year_rows(), YEAR)
    outcome = await _import(session, _year_rows(per_month=9), YEAR)
    assert (outcome.status, outcome.removed) == ("applied", 12)


async def test_resending_the_last_applied_csv_discards_the_held_one(session):
    await _import(session, _rows(10))
    await _import(session, _rows(2))
    assert (await _import(session, _rows(10))).status == "duplicate"
    assert await confirm_held(session, HH) is None


async def test_csv_with_only_a_header_is_held(session):
    await _import(session, _rows(2))
    outcome = await _import(session, [])
    assert (outcome.status, outcome.removed) == ("held", 2)
    assert await _expense(session) == 200
