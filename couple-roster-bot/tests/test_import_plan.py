"""取り込みの読み取りと分類 (純粋な関数)。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.importer.plan import UNKNOWN_RELATION_NOTE, Action, Kind, plan_rows, summarize
from app.importer.reader import TableError, decode_csv, map_header, read_table
from app.repositories.entries import Candidate, Entry

T = datetime(2026, 12, 1, tzinfo=UTC)


def _entry(id: int = 1, version: int = 2, **kw) -> Entry:
    base = dict(
        id=id, name="山田 太郎", kana="やまだ たろう", postal_code="100-0001", address1="東京都千代田区千代田1-1",
        address2=None, relation="親戚", side=None, note=None, created_by="U", updated_by="U",
        created_at=T, updated_at=T, version=version,
    )
    base.update(kw)
    return Entry(**base)


def _cand(e: Entry, deleted: bool = False) -> Candidate:
    return Candidate(id=e.id, name=e.name, kana=e.kana, postal_code=e.postal_code, address1=e.address1,
                     relation=e.relation, deleted=deleted)


# ── 読み取り ───────────────────────────────────────────────────────────────


def test_map_header_accepts_aliases() -> None:
    header = ["氏名", "フリガナ", "〒", "住所１", "住所２", "続柄", "備考", "ID", "version", "なにか"]
    assert map_header(header) == {
        0: "name", 1: "kana", 2: "postal_code", 3: "address1", 4: "address2", 5: "relation", 6: "note",
        7: "id", 8: "version",
    }
    assert map_header(["名前", "氏名", "住所(番地まで)"]) == {0: "name", 2: "address1"}


def test_read_table_skips_blank_rows_and_parses_ids() -> None:
    table = [
        ["名前", "住所", "id", "version"],
        ["山田", "東京都", "12", "3"],
        ["", " ", "", ""],
        ["佐藤", "大阪府"],
        ["鈴木", "愛知県", "x1", ""],
    ]
    rows = read_table(table, max_rows=10)
    assert [(r.row_number, r.id, r.version, r.bad_id) for r in rows] == [
        (2, 12, 3, None), (4, None, None, None), (5, None, None, "x1"),
    ]
    assert rows[1].values == {"name": "佐藤", "address1": "大阪府"}


def test_read_table_errors() -> None:
    with pytest.raises(TableError, match="名前"):
        read_table([["電話", "住所"], ["1", "x"]], max_rows=10)
    with pytest.raises(TableError, match="多すぎ"):
        read_table([["名前", "住所"], *[["a", "b"]] * 3], max_rows=2)
    assert read_table([], max_rows=10) == []


def test_decode_csv_utf8_bom_and_cp932() -> None:
    text = "氏名,住所\r\n山田 太郎,東京都千代田区\r\n"
    assert decode_csv(("﻿" + text).encode("utf-8")) == [["氏名", "住所"], ["山田 太郎", "東京都千代田区"]]
    assert decode_csv(text.encode("cp932"))[1][0] == "山田 太郎"
    with pytest.raises(TableError, match="文字コード"):
        decode_csv(b"\x81\x7f\xfd")


# ── 分類 ───────────────────────────────────────────────────────────────────

HEADER = ["名前", "ふりがな", "郵便番号", "住所", "間柄", "メモ", "id", "version"]


def _plan(rows: list[list[str]], entries: list[Entry], deleted: list[Entry] | None = None):
    table = [HEADER, *rows]
    cands = [_cand(e) for e in entries] + [_cand(e, deleted=True) for e in deleted or []]
    return plan_rows(read_table(table, max_rows=100), {e.id: e for e in entries}, cands)


def _row(**kw: str) -> list[str]:
    base = {"名前": "山田 太郎", "ふりがな": "やまだ たろう", "郵便番号": "100-0001",
            "住所": "東京都千代田区千代田1-1", "間柄": "親戚", "メモ": "", "id": "1", "version": "2"}
    base.update(kw)
    return [base[h] for h in HEADER]


def test_rows_with_id() -> None:
    e = _entry()
    planned = _plan(
        [
            _row(),  # 変更なし
            _row(メモ="連名: 花子"),  # 更新
            _row(メモ="古い写しで直した", version="1"),  # 競合
            _row(id="99"),  # 見つからない
            _row(ふりがな="ヤマダ タロウ", 郵便番号="1000001"),  # 正規化すると同じ → 変更なし
        ],
        [e],
    )
    assert [p.kind for p in planned] == [Kind.UNCHANGED, Kind.UPDATE, Kind.CONFLICT, Kind.ERROR, Kind.UNCHANGED]
    upd = planned[1]
    assert upd.default_action == Action.UPDATE and upd.entry_id == 1 and upd.version == 2
    assert upd.data["note"] == "連名: 花子"
    assert planned[2].default_action == Action.SKIP
    assert "見つかりません" in (planned[3].message or "")


def test_rows_without_id_new_duplicate_and_errors() -> None:
    e = _entry()
    planned = _plan(
        [
            _row(id="", version="", 名前="佐藤 花子", ふりがな="", 郵便番号="530-0001", 住所="大阪府大阪市北区梅田1-1"),
            _row(id="", version="", 名前="山田太郎", 住所="東京都千代田区千代田一丁目1番"),  # 同じ人
            _row(id="", version="", 郵便番号="", 住所="北海道札幌市"),  # 名前だけ同じ → 同じ人かも
            _row(id="", version="", 名前="佐藤花子", ふりがな="", 郵便番号="530-0001", 住所="梅田1-1"),  # 表の中の重複
            _row(id="", version="", 住所=""),  # 必須の欠け
            _row(id="", version="", 名前="田中", 郵便番号="12", 住所="x"),  # 郵便番号の形
        ],
        [e],
    )
    kinds = [p.kind for p in planned]
    assert kinds == [Kind.NEW, Kind.DUPLICATE, Kind.DUPLICATE, Kind.DUPLICATE, Kind.ERROR, Kind.ERROR]
    assert planned[0].default_action == Action.CREATE
    exact, suspect, in_table = planned[1], planned[2], planned[3]
    assert exact.default_action == Action.SKIP and exact.entry_id == 1 and exact.version == 2
    assert exact.matches[0]["label"] == "同じ人"
    assert suspect.default_action is None
    assert Action.UPDATE in suspect.choices()
    assert in_table.entry_id is None and "2 行目" in (in_table.message or "")
    assert Action.UPDATE not in in_table.choices()
    assert "住所" in (planned[4].message or "")
    summary = summarize(planned)
    assert summary["new"] == 1 and summary["duplicate"] == 3 and summary["error"] == 2
    assert summary["needs_choice"] == 1


def test_relation_aliases_and_unknown() -> None:
    planned = _plan(
        [
            _row(id="", version="", 名前="A", ふりがな="", 郵便番号="", 住所="a", 間柄="友人"),
            _row(id="", version="", 名前="B", ふりがな="", 郵便番号="", 住所="b", 間柄="いとこ"),
            _row(id="", version="", 名前="C", ふりがな="", 郵便番号="", 住所="c", 間柄=""),
        ],
        [],
    )
    assert [p.data["relation"] for p in planned] == ["友人・知人", "その他", "その他"]
    assert planned[0].message is None
    assert planned[1].message == UNKNOWN_RELATION_NOTE


def test_deleted_people_do_not_count_as_duplicates() -> None:
    gone = _entry(id=5)
    planned = _plan([_row(id="", version="")], [], deleted=[gone])
    assert planned[0].kind == Kind.NEW


def test_bad_id_is_error() -> None:
    planned = _plan([_row(id="abc")], [_entry()])
    assert planned[0].kind == Kind.ERROR
