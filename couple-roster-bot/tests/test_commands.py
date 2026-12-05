from __future__ import annotations

import pytest

from app import commands as cmd


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("検索 山田", cmd.Search("山田")),
        ("検索　山田 花子", cmd.Search("山田 花子")),
        ("検索山田", cmd.Search("山田")),
        ("一覧", cmd.ListEntries()),
        ("一覧 親戚", cmd.ListEntries(relation="親戚")),
        ("一覧　友人", cmd.ListEntries(relation="友人・知人")),
        ("一覧 兄", cmd.ListEntries(relation="兄弟姉妹")),
        ("一覧 妻側", cmd.ListEntries(side="妻側")),
        ("一覧 夫", cmd.ListEntries(side="夫側")),
        ("書き出し", cmd.Export()),
        ("使い方", cmd.Help()),
        ("ヘルプ", cmd.Help()),
        ("HELP", cmd.Help()),
        ("こんにちは", cmd.Unknown()),
    ],
)
def test_parse_text(text: str, expected: cmd.Command) -> None:
    assert cmd.parse_text(text) == expected


def test_search_without_term_is_invalid() -> None:
    assert isinstance(cmd.parse_text("検索"), cmd.Invalid)


def test_list_with_unknown_filter_is_invalid() -> None:
    result = cmd.parse_text("一覧 いとこ")
    assert isinstance(result, cmd.Invalid)
    assert "親戚" in result.message


def test_search_query_is_truncated() -> None:
    result = cmd.parse_text("検索 " + "あ" * 80)
    assert isinstance(result, cmd.Search)
    assert len(result.query) == cmd.MAX_QUERY_CHARS


def test_postback_roundtrip() -> None:
    assert cmd.parse_postback(cmd.search_postback("山田 花", 10)) == cmd.Search("山田 花", 10)
    lst = cmd.ListEntries(relation="友人・知人")
    assert cmd.parse_postback(cmd.list_postback(lst, 20)) == cmd.ListEntries(relation="友人・知人", offset=20)
    side = cmd.ListEntries(side="妻側")
    assert cmd.parse_postback(cmd.list_postback(side, 10)) == cmd.ListEntries(side="妻側", offset=10)


@pytest.mark.parametrize(
    "data",
    ["", "a=delete&o=0", "a=search&o=0", "a=list&o=-1", "a=list&o=x", "a=list&r=いとこ&o=0", "a=list&s=x&o=0"],
)
def test_postback_rejects_unknown_or_tampered(data: str) -> None:
    assert cmd.parse_postback(data) == cmd.Unknown()
