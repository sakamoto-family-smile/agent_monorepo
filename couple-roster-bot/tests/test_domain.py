from __future__ import annotations

import pytest

from app.domain import RELATIONS, EntryInput, ValidationError, normalize_kana, normalize_postal, to_hiragana


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1000001", "100-0001"),
        ("100-0001", "100-0001"),
        ("〒１００－０００１", "100-0001"),
        ("100ー0001", "100-0001"),
        (" 100 0001 ", "100-0001"),
    ],
)
def test_normalize_postal(raw: str, expected: str) -> None:
    assert normalize_postal(raw) == expected


@pytest.mark.parametrize("raw", ["100-001", "abc-defg", "1000-001", "12345678"])
def test_normalize_postal_rejects_bad_shape(raw: str) -> None:
    with pytest.raises(ValidationError, match="郵便番号"):
        normalize_postal(raw)


def test_to_hiragana_converts_katakana_only() -> None:
    assert to_hiragana("ヤマダ タロウ・ヴ・ヶ・ABC") == "やまだ たろう・ゔ・ゖ・ABC"


def test_normalize_kana_handles_halfwidth_and_spaces() -> None:
    assert normalize_kana("ﾔﾏﾀﾞ　 ﾀﾛｳ") == "やまだ たろう"


def test_validate_normalizes_all_fields() -> None:
    inp = EntryInput.validate(
        name="  山田　太郎 ",
        kana="ヤマダ タロウ",
        postal_code="1000001",
        address1="東京都千代田区千代田１－１",
        address2="",
        relation="親戚",
        side="夫側",
        note="  ",
    )
    assert inp.name == "山田 太郎"
    assert inp.kana == "やまだ たろう"
    assert inp.postal_code == "100-0001"
    assert inp.address1 == "東京都千代田区千代田1-1"
    assert inp.address2 is None
    assert inp.side == "夫側"
    assert inp.note is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": " "}, "名前を入れてください"),
        ({"address1": ""}, "住所を入れてください"),
        ({"relation": "いとこ"}, "間柄は"),
        ({"side": "両方"}, "側は"),
        ({"kana": "yamada"}, "ふりがな"),
        ({"name": "あ" * 101}, "名前は 100 文字まで"),
        ({"note": "x" * 1001}, "メモは 1000 文字まで"),
    ],
)
def test_validate_rejects(overrides: dict[str, str], message: str) -> None:
    values = {"name": "山田", "address1": "東京都", "relation": "親戚", **overrides}
    with pytest.raises(ValidationError, match=message):
        EntryInput.validate(**values)


def test_relations_are_fixed() -> None:
    assert RELATIONS == ("父", "母", "兄弟姉妹", "祖父母", "子", "親戚", "友人・知人", "仕事関係", "その他")
