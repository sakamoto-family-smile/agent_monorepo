"""名簿の読み書き (SQLite と Postgres の両方で流す)。"""
from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.db.tables import entries, entry_history
from app.repositories import entries as repo

from conftest import HUSBAND, KANA_SUFFIX, START, WIFE, add, make_input


def test_create_returns_entry_and_writes_history(engine: Engine) -> None:
    entry = add(engine, side="夫側", note="連名: 花子")
    assert entry.id > 0
    assert entry.name == "山田 太郎"
    assert entry.version == 1
    assert entry.created_by == HUSBAND
    with engine.connect() as conn:
        history = conn.execute(sa.select(entry_history)).mappings().all()
    assert len(history) == 1
    assert history[0]["action"] == "create"
    assert history[0]["after"]["note"] == "連名: 花子"
    assert history[0]["before"] is None


def test_search_matches_each_field(engine: Engine) -> None:
    target = add(engine, address2="メゾン千代田 101", note="年賀状は連名")
    add(engine, name="佐藤 花子", kana="さとう はなこ", postal_code="530-0001", address1="大阪府大阪市北区梅田1-1")
    with engine.connect() as conn:
        for term in ("山田", "やまだ", "ヤマダ", "ﾔﾏﾀﾞ", "100-0001", "千代田区", "メゾン", "連名"):
            page = repo.search(conn, term, limit=10)
            assert [e.id for e in page.items] == [target.id], term


def test_search_requires_all_terms(engine: Engine) -> None:
    add(engine, name="山田 太郎", address1="東京都千代田区")
    hanako = add(engine, name="山田 花子", kana="やまだ はなこ", address1="大阪府大阪市")
    with engine.connect() as conn:
        page = repo.search(conn, "山田 大阪", limit=10)
    assert [e.id for e in page.items] == [hanako.id]


def test_search_is_case_insensitive_for_ascii(engine: Engine) -> None:
    entry = add(engine, address2="Park Tower 3F")
    with engine.connect() as conn:
        assert [e.id for e in repo.search(conn, "park tower", limit=10).items] == [entry.id]


def test_search_escapes_like_wildcards(engine: Engine) -> None:
    add(engine, note="100%確認済み")
    add(engine, name="佐藤", kana=None, note="未確認")
    with engine.connect() as conn:
        assert repo.search(conn, "%", limit=10).total == 1
        assert repo.search(conn, "_", limit=10).total == 0
        assert repo.search(conn, "   ", limit=10).total == 0


def test_list_orders_by_kana_with_missing_kana_last(engine: Engine) -> None:
    add(engine, name="渡辺", kana="わたなべ")
    add(engine, name="無記名", kana=None)
    add(engine, name="青木", kana="あおき")
    with engine.connect() as conn:
        page = repo.list_entries(conn, limit=10)
    assert [e.name for e in page.items] == ["青木", "渡辺", "無記名"]


def test_list_filters_and_paginates(engine: Engine) -> None:
    for i in range(12):
        add(engine, name=f"親戚{i:02d}", kana="しんせき" + KANA_SUFFIX[i], relation="親戚", side="妻側" if i % 2 else "夫側")
    add(engine, name="友人", kana="ゆうじん", relation="友人・知人")
    with engine.connect() as conn:
        first = repo.list_entries(conn, relation="親戚", limit=10)
        second = repo.list_entries(conn, relation="親戚", limit=10, offset=10)
        wife = repo.list_entries(conn, side="妻側", limit=20)
        counts = repo.count_by_relation(conn)
    assert first.total == 12
    assert len(first.items) == 10
    assert first.next_offset == 10
    assert [e.name for e in second.items] == ["親戚10", "親戚11"]
    assert second.next_offset is None
    assert wife.total == 6
    assert counts == {"親戚": 12, "友人・知人": 1}


def test_deleted_entries_are_hidden(engine: Engine) -> None:
    entry = add(engine)
    with engine.begin() as conn:
        conn.execute(entries.update().where(entries.c.id == entry.id).values(deleted_at=START))
    with engine.connect() as conn:
        assert repo.get(conn, entry.id) is None
        assert repo.search(conn, "山田", limit=10).total == 0
        assert repo.list_entries(conn, limit=10).total == 0


# ── 更新・削除・復元 (PR2) ──────────────────────────────────────────────────


def _history(engine: Engine, entry_id: int) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(
            sa.select(entry_history).where(entry_history.c.entry_id == entry_id).order_by(entry_history.c.id)
        ).mappings()
        return [dict(r) for r in rows]


def test_update_bumps_version_and_keeps_history(engine: Engine) -> None:
    entry = add(engine)
    with engine.begin() as conn:
        updated = repo.update(
            conn, entry.id, make_input(address1="大阪府大阪市北区梅田1-1"), WIFE, START, expected_version=1
        )
    assert updated.version == 2
    assert updated.address1 == "大阪府大阪市北区梅田1-1"
    assert updated.updated_by == WIFE
    assert updated.created_by == HUSBAND
    history = _history(engine, entry.id)
    assert [h["action"] for h in history] == ["create", "update"]
    assert history[1]["before"]["address1"] == "東京都千代田区千代田1-1"
    assert history[1]["after"]["address1"] == "大阪府大阪市北区梅田1-1"
    assert history[1]["changed_by"] == WIFE


def test_update_with_old_version_conflicts(engine: Engine) -> None:
    entry = add(engine)
    with engine.begin() as conn:
        repo.update(conn, entry.id, make_input(note="妻が直した"), WIFE, START, expected_version=1)
    with pytest.raises(repo.VersionConflict), engine.begin() as conn:
        repo.update(conn, entry.id, make_input(note="夫が直した"), HUSBAND, START, expected_version=1)
    with engine.connect() as conn:
        current = repo.get(conn, entry.id)
    assert current is not None and current.note == "妻が直した"
    assert len(_history(engine, entry.id)) == 2


def test_update_missing_or_deleted_is_not_found(engine: Engine) -> None:
    entry = add(engine)
    with engine.begin() as conn:
        repo.delete(conn, entry.id, WIFE, START, expected_version=1)
    for entry_id in (entry.id, 9999):
        with pytest.raises(repo.EntryNotFound), engine.begin() as conn:
            repo.update(conn, entry_id, make_input(), HUSBAND, START, expected_version=2)


def test_delete_and_restore(engine: Engine) -> None:
    entry = add(engine)
    with pytest.raises(repo.VersionConflict), engine.begin() as conn:
        repo.delete(conn, entry.id, WIFE, START, expected_version=5)
    with engine.begin() as conn:
        repo.delete(conn, entry.id, WIFE, START, expected_version=1)
    with engine.connect() as conn:
        assert repo.get(conn, entry.id) is None
        deleted = [c for c in repo.candidates(conn, include_deleted=True) if c.id == entry.id]
        assert deleted and deleted[0].deleted
        assert repo.candidates(conn, include_deleted=False) == []
    with pytest.raises(repo.EntryNotFound), engine.begin() as conn:
        repo.delete(conn, entry.id, WIFE, START, expected_version=2)
    with engine.begin() as conn:
        restored = repo.restore(conn, entry.id, HUSBAND, START)
    assert restored.version == 3
    with pytest.raises(repo.EntryNotFound), engine.begin() as conn:
        repo.restore(conn, entry.id, HUSBAND, START)
    assert [h["action"] for h in _history(engine, entry.id)] == ["create", "delete", "restore"]


def test_get_many_skips_deleted(engine: Engine) -> None:
    a = add(engine)
    b = add(engine, name="佐藤")
    with engine.begin() as conn:
        repo.delete(conn, b.id, WIFE, START, expected_version=1)
    with engine.connect() as conn:
        assert set(repo.get_many(conn, [a.id, b.id])) == {a.id}
        assert repo.get_many(conn, []) == {}
