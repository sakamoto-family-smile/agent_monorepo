"""重複の判定 (純粋な関数)。表記ゆれの実例を表にして確かめる。"""
from __future__ import annotations

import pytest

from app.dedupe import (
    Level,
    Person,
    address_key,
    compare,
    find_matches,
    find_pairs,
    kana_key,
    name_key,
    street_key,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("東京都千代田区千代田一丁目2番3号", "東京都千代田区千代田1-2-3"),
        ("東京都千代田区千代田1-2-3", "東京都千代田区千代田1-2-3"),
        ("東京都千代田区千代田１－２－３", "東京都千代田区千代田1-2-3"),
        ("東京都千代田区千代田1ー2ー3", "東京都千代田区千代田1-2-3"),
        ("東京都 千代田区 千代田 1丁目2-3", "東京都千代田区千代田1-2-3"),
        ("大阪市北区梅田十二丁目3番地", "大阪市北区梅田12-3"),
        ("大阪市北区梅田二十三丁目4番5号", "大阪市北区梅田23-4-5"),
        ("横浜市中区1の2の3", "横浜市中区1-2-3"),
        ("", ""),
    ],
)
def test_address_key(raw: str, expected: str) -> None:
    assert address_key(raw) == expected


def test_street_key() -> None:
    assert street_key("東京都千代田区千代田一丁目2番3号") == "1-2-3"
    assert street_key("千代田1-2-3") == "1-2-3"
    assert street_key("東京都千代田区") == ""


def test_name_and_kana_keys_ignore_spaces_and_width() -> None:
    assert name_key("山田 太郎") == name_key("山田　太郎") == name_key("山田太郎")
    assert kana_key("ヤマダ タロウ") == kana_key("やまだたろう") == kana_key("ﾔﾏﾀﾞﾀﾛｳ")


BASE = Person(name="山田 太郎", kana="やまだ たろう", postal_code="100-0001", address1="東京都千代田区千代田1-2-3", id=1)


@pytest.mark.parametrize(
    ("other", "level"),
    [
        # 名前 + 住所 (書き方違い)
        (Person(name="山田太郎", address1="東京都千代田区千代田一丁目2番3号"), Level.EXACT),
        # 名前 + 郵便番号 (住所は違う書き方: 市区町村を省いた)
        (Person(name="山田 太郎", postal_code="100-0001", address1="千代田1-2-3"), Level.EXACT),
        # 名前 + 郵便番号 (番地が違っても郵便番号が同じなら同じ人とみなす)
        (Person(name="山田 太郎", postal_code="100-0001", address1="千代田9-9"), Level.EXACT),
        # 名前だけ同じ (引っ越し・同姓同名)
        (Person(name="山田 太郎", postal_code="530-0001", address1="大阪府大阪市北区梅田1-1"), Level.SUSPECT),
        # 漢字の違い (斉藤・齋藤のような) をふりがな + 郵便番号で拾う
        (Person(name="山田 太朗", kana="ヤマダ タロウ", postal_code="100-0001", address1="別の書き方"), Level.SUSPECT),
        # ふりがな + 住所
        (Person(name="山田 多郎", kana="やまだたろう", address1="東京都千代田区千代田1-2-3"), Level.SUSPECT),
        # 住所だけ同じ (家族)
        (Person(name="山田 花子", kana="やまだ はなこ", address1="東京都千代田区千代田1-2-3"), Level.INFO),
        # 郵便番号 + 番地が同じ (家族。市区町村の書き方違い)
        (Person(name="山田 花子", postal_code="100-0001", address1="千代田区千代田1-2-3"), Level.INFO),
    ],
)
def test_compare_levels(other: Person, level: Level) -> None:
    verdict = compare(BASE, other)
    assert verdict is not None
    assert verdict.level == level
    # 向きを変えても同じ判定
    back = compare(other, BASE)
    assert back is not None and back.level == level


@pytest.mark.parametrize(
    "other",
    [
        Person(name="佐藤 花子", kana="さとう はなこ", postal_code="100-0001", address1="千代田9-9"),
        Person(name="山田 次郎", kana="やまだ じろう", postal_code="530-0001", address1="大阪府"),
        # ふりがなだけ同じで住所も郵便番号も違う
        Person(name="山田 太朗", kana="やまだ たろう", postal_code="530-0001", address1="大阪府"),
    ],
)
def test_compare_unrelated(other: Person) -> None:
    assert compare(BASE, other) is None


def test_missing_kana_and_postal_do_not_match_each_other() -> None:
    a = Person(name="佐藤", address1="東京都A")
    b = Person(name="鈴木", address1="大阪府B")
    assert compare(a, b) is None


def test_find_matches_skips_self_and_sorts_by_level() -> None:
    people = [
        Person(name="山田 花子", address1="東京都千代田区千代田1-2-3", id=5),
        BASE,
        Person(name="山田 太郎", address1="大阪府", id=3),
        Person(name="山田太郎", postal_code="100-0001", address1="x", id=4),
    ]
    matches = find_matches(BASE, people)
    assert [(m.other.id, m.verdict.level) for m in matches] == [
        (4, Level.EXACT),
        (3, Level.SUSPECT),
        (5, Level.INFO),
    ]


def test_find_pairs_only_strong_levels() -> None:
    people = [
        BASE,
        Person(name="山田太郎", address1="東京都千代田区千代田一丁目2番3号", id=2),
        Person(name="山田 花子", address1="東京都千代田区千代田1-2-3", id=3),
        Person(name="佐藤", address1="大阪府", id=4),
    ]
    pairs = find_pairs(people)
    assert [(p.a.id, p.b.id, p.verdict.level) for p in pairs] == [(1, 2, Level.EXACT)]
    with_info = find_pairs(people, levels=frozenset(Level))
    assert {(p.a.id, p.b.id) for p in with_info} == {(1, 2), (1, 3), (2, 3)}
