"""「資産推移」の CSV の取り込み。"""

from __future__ import annotations

from datetime import date

import pytest
from agents.asset_csv import is_asset_csv, parse_asset_csv
from repositories.asset_history import load_history
from repositories.import_batch import APPLIED, list_by_status
from services.csv_intake import receive_csv

from tests.fixtures.build_sample_csv import build_csv
from tests.test_import_service import session  # noqa: F401

HH = "family"
HEADER = "日付,合計（円）,預金・現金（円）,株式(現物)（円）"


def asset_csv(*rows: str, header: str = HEADER, encoding: str = "cp932") -> bytes:
    return "\r\n".join([header, *rows, ""]).encode(encoding)


async def _receive(session, raw: bytes) -> str:  # noqa: F811
    return (await receive_csv(session, HH, raw, file_name="資産推移.csv", source="line")).text


@pytest.mark.parametrize("encoding", ["cp932", "utf-8", "utf-8-sig"])
def test_reads_days_in_order(encoding):
    raw = asset_csv('2026/11/30,"1,300","1,000",300', "2026/11/29,1200,1200,", encoding=encoding)
    assert is_asset_csv(raw)
    assert [(d.day, d.amounts) for d in parse_asset_csv(raw)] == [
        (date(2026, 11, 29), {"預金・現金": 1200, "株式(現物)": 0}),
        (date(2026, 11, 30), {"預金・現金": 1000, "株式(現物)": 300}),
    ]


def test_transactions_csv_is_not_asset_csv():
    assert not is_asset_csv(build_csv())
    assert not is_asset_csv(b"")


@pytest.mark.parametrize(
    "rows",
    [
        (),
        ("2026/11/30,1300,1000",),  # 途中で切れた行
        ("2026/11/30,1300,1000,30",),  # 合計が合わない
        ("2026-11-30x,1300,1000,300",),
        ("2026/11/30,1300,abc,300",),
        ("2026/11/29,1300,1000,300", "2026/11/30,,,"),  # 値の無い日
        ("2026/11/30,1300,1000,300", "2026/11/30,500,500,0"),  # 同じ日が 2 つ
        ("9999/12/31,1300,1000,300",),
    ],
)
def test_broken_file_is_rejected(rows):
    with pytest.raises(ValueError, match="資産推移|行目"):
        parse_asset_csv(asset_csv(*rows))


@pytest.mark.parametrize("header", [HEADER + ",", HEADER + "," + "あ" * 65])
def test_bad_column_name_is_rejected(header):
    with pytest.raises(ValueError, match="列を読めません"):
        parse_asset_csv(asset_csv("2026/11/30,1300,1000,300,0", header=header))


async def test_non_csv_is_a_value_error(session):  # noqa: F811
    with pytest.raises(ValueError):
        await _receive(session, b"%PDF-1.4\r%\xe2\xe3\r\n1 0 obj\r\n")


async def test_import_replaces_only_days_in_the_file(session):  # noqa: F811
    first = asset_csv("2026/11/29,1200,1200,0", "2026/11/30,1300,1000,300")
    assert "新規 2 日・更新 0 日" in await _receive(session, first)
    assert "取り込み済み" in await _receive(session, first)
    # 種類の列が減った CSV でも、前の種類の残高が残らない
    again = asset_csv("2026/11/30,900,900", "2026/12/01,950,950", header="日付,合計（円）,預金・現金（円）")
    assert "新規 1 日・更新 1 日" in await _receive(session, again)
    assert await load_history(session, HH) == {
        date(2026, 11, 29): {"預金・現金": 1200, "株式(現物)": 0},
        date(2026, 11, 30): {"預金・現金": 900},
        date(2026, 12, 1): {"預金・現金": 950},
    }
    # 明細の「取り込み済みの期間」には影響しない
    assert await list_by_status(session, HH, APPLIED) == []


async def test_upload_api_points_to_line(client):
    files = {"file": ("a.csv", asset_csv("2026/11/30,1300,1000,300"), "text/csv")}
    response = await client.post("/api/upload", files=files)
    assert response.status_code == 422
    assert "LINE" in response.json()["detail"]
