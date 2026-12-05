"""スプレッドシートへの書き出し (共有の確認・取り込んでいない変更の検出・列と並び)。SQLite と Postgres で流す。"""
from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.db.tables import exports
from app.repositories import entries as repo
from app.sheets import export as export_mod
from app.sheets.client import Permission, SheetsError
from app.sheets.export import Status, run_export, share_problems
from app.sheets.layout import HEADER, META_COLUMNS, find_pending

from conftest import (
    HUSBAND,
    OWNER_EMAIL,
    SA_EMAIL,
    START,
    FakeClock,
    FakeSheets,
    add,
    make_input,
    make_settings,
)

SHEET = "名簿"


@pytest.fixture
def settings(db_url: str):
    return make_settings(db_url)


def _export(engine: Engine, sheets: FakeSheets, settings, **kw):
    return run_export(engine, sheets, settings, by=HUSBAND, clock=FakeClock(), **kw)


def _records(engine: Engine) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(sa.select(exports).order_by(exports.c.id)).mappings()]


def test_export_writes_header_rows_sorted_by_relation_then_kana(engine: Engine, settings) -> None:
    add(engine, name="渡辺", kana="わたなべ", relation="友人・知人")
    a = add(engine, name="青木", kana="あおき", relation="親戚", side="妻側", note="連名")
    add(engine, name="無記名", kana=None, relation="親戚")
    add(engine, name="父", kana="ちち", relation="父")
    sheets = FakeSheets()
    result = _export(engine, sheets, settings)
    assert result.status == Status.OK
    assert result.row_count == 4
    rows = sheets.sheets[SHEET]
    assert tuple(rows[0]) == HEADER
    assert [r[2] for r in rows[1:]] == ["父", "青木", "無記名", "渡辺"]
    assert rows[2] == ["親戚", "妻側", "青木", "あおき", "100-0001", "東京都千代田区千代田1-1", "", "連名",
                       "2026-12-05", str(a.id), "1"]
    assert sheets.meta == META_COLUMNS == (9, 11)
    assert _records(engine)[0]["status"] == "ok"
    assert _records(engine)[0]["row_count"] == 4


def test_export_skips_deleted(engine: Engine, settings) -> None:
    e = add(engine)
    add(engine, name="佐藤")
    with engine.begin() as conn:
        repo.delete(conn, e.id, HUSBAND, START, expected_version=1)
    sheets = FakeSheets()
    _export(engine, sheets, settings)
    assert [r[2] for r in sheets.sheets[SHEET][1:]] == ["佐藤"]


@pytest.mark.parametrize(
    ("perm", "problem"),
    [
        (Permission("anyone", "reader", None), "リンクを知っている全員"),
        (Permission("domain", "reader", None), "組織"),
        (Permission("user", "reader", "stranger@example.com"), "stranger@example.com"),
        (Permission("group", "reader", "family@googlegroups.com"), "family@googlegroups.com"),
    ],
)
def test_export_refuses_wide_sharing(engine: Engine, settings, perm: Permission, problem: str) -> None:
    sheets = FakeSheets()
    sheets.perms.append(perm)
    result = _export(engine, sheets, settings)
    assert result.status == Status.SHARED_TOO_WIDELY
    assert any(problem in p for p in result.problems)
    assert sheets.writes == 0
    assert _records(engine)[0]["status"] == "shared_too_widely"


def test_share_problems_allows_service_account_and_listed() -> None:
    perms = [Permission("user", "owner", OWNER_EMAIL), Permission("user", "writer", SA_EMAIL)]
    assert share_problems(perms, frozenset({OWNER_EMAIL}), SA_EMAIL) == []
    # OAuth (サービスアカウントなし) のときは、自分のアドレスも許可リストに入れる必要がある
    assert share_problems(perms, frozenset({OWNER_EMAIL}), None) == [f"{SA_EMAIL} への共有"]


def test_export_refuses_pending_changes_unless_forced(engine: Engine, settings) -> None:
    e = add(engine)
    sheets = FakeSheets()
    _export(engine, sheets, settings)
    rows = sheets.sheets[SHEET]
    rows[1][5] = "大阪府大阪市"  # 住所を直した
    rows.append(["親戚", "", "新しい人", "", "", "東京都", "", "", "", "", ""])
    result = _export(engine, sheets, settings)
    assert result.status == Status.PENDING_CHANGES
    assert result.pending.edited_rows == (2,)
    assert result.pending.new_rows == (3,)
    assert sheets.writes == 1
    forced = _export(engine, sheets, settings, force=True)
    assert forced.status == Status.OK
    assert sheets.sheets[SHEET][1][5] == e.address1
    assert len(sheets.sheets[SHEET]) == 2


def test_rows_stale_after_line_edit_are_not_pending(engine: Engine, settings) -> None:
    e = add(engine)
    sheets = FakeSheets()
    _export(engine, sheets, settings)
    with engine.begin() as conn:
        repo.update(conn, e.id, make_input(note="LINE で直した"), HUSBAND, START, expected_version=1)
    # シートは version 1 のまま (古い)。DB を優先するので取り込み待ちにはしない
    assert _export(engine, sheets, settings).status == Status.OK


def test_export_maps_google_errors(engine: Engine, settings) -> None:
    sheets = FakeSheets(error=SheetsError(403, "forbidden"))
    result = _export(engine, sheets, settings)
    assert result.status == Status.ERROR
    assert "サービスアカウント" in result.error
    sheets.error = SheetsError(404, "nf")
    assert "SHEETS_SPREADSHEET_ID" in _export(engine, sheets, settings).error
    sheets.error = SheetsError(500, "x")
    assert "500" in _export(engine, sheets, settings).error
    assert [r["status"] for r in _records(engine)] == ["error", "error", "error"]


def test_export_unexpected_error_is_reported(engine: Engine, settings) -> None:
    class Broken(FakeSheets):
        def read(self, spreadsheet_id: str, sheet: str):  # type: ignore[override]
            raise ConnectionError("down")

    result = _export(engine, Broken(), settings)
    assert result.status == Status.ERROR
    assert "ConnectionError" in result.error


def test_export_not_configured_and_busy(engine: Engine, settings) -> None:
    assert run_export(engine, None, settings, by=HUSBAND, clock=FakeClock()).status == Status.NOT_CONFIGURED
    lock: threading.Lock = export_mod._LOCK
    lock.acquire()
    try:
        assert _export(engine, FakeSheets(), settings).status == Status.BUSY
    finally:
        lock.release()


# ── find_pending (純粋な関数) ───────────────────────────────────────────────


def _entry(**kw) -> repo.Entry:
    base = dict(
        id=1, name="山田", kana=None, postal_code=None, address1="東京都", address2=None, relation="親戚",
        side=None, note=None, created_by=HUSBAND, updated_by=HUSBAND,
        created_at=datetime(2026, 1, 1, tzinfo=UTC), updated_at=datetime(2026, 1, 1, tzinfo=UTC), version=2,
    )
    base.update(kw)
    return repo.Entry(**base)


def _row(**kw) -> list[str]:
    values = dict(zip(HEADER, ["親戚", "", "山田", "", "", "東京都", "", "", "2026-01-01", "1", "2"], strict=True))
    values.update(kw)
    return [values[h] for h in HEADER]


def test_find_pending_cases() -> None:
    entries = {1: _entry()}
    header = list(HEADER)
    assert find_pending([], entries).total == 0
    assert find_pending([header], entries).total == 0
    assert find_pending([header, _row()], entries).total == 0
    # 空白だけの違い・更新日の違いは変更ではない
    assert find_pending([header, _row(名前=" 山田 ", 更新日="2026-12-31")], entries).total == 0
    assert find_pending([header, _row(メモ="追記")], entries).edited_rows == (2,)
    # 古い version・DB に無い id は数えない
    assert find_pending([header, _row(メモ="追記", version="1")], entries).total == 0
    assert find_pending([header, _row(id="99")], entries).total == 0
    # 空の行は飛ばす。id の無い行は新規
    sheet = [header, _row(), [""] * len(HEADER), _row(id="", version="", 名前="佐藤")]
    assert find_pending(sheet, entries).new_rows == (4,)
    # 見出しが名簿と違う表 (年賀状ソフトから貼った) は全部「不明」
    pasted = [["氏名", "住所"], ["山田", "東京都"], ["佐藤", "大阪府"]]
    assert find_pending(pasted, entries).unknown_rows == (2, 3)
