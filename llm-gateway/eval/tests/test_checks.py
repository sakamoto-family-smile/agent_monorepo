from datetime import UTC, date, datetime

from llm_eval import checks
from llm_eval.calendar import NYSE, TSE

DISCLAIMER = "将来の株価を保証するものでも投資助言でもありません。投資判断は自己責任で行ってください。"


def _report(**kw):
    r = {
        "id": 1, "ticker": "6702.T", "created_at": "2026-11-27 08:30:00",  # JST 17:30 (金)
        "report_text": f"P10: 3,300.00\nP50: 3573\nP90 は 3850.00 円\n{DISCLAIMER}\n総合判断: 中立 / 確信度: 中",
        "stance": "neutral", "base_close": 3577.0, "base_date": "2026-11-27",
        "forecast_bands": {"10": 3300.0, "50": 3573.0, "90": 3850.0},
        "input_status": {"base_date": "2026-11-27"},
    }
    r.update(kw)
    return r


def test_expected_base_date_tse():
    jst_1630 = datetime(2026, 11, 27, 7, 30, tzinfo=UTC)  # 金 16:30 JST: 当日の終値はまだ見ない
    assert checks.expected_base_date(jst_1630, TSE) == date(2026, 11, 26)
    jst_1730 = datetime(2026, 11, 27, 8, 30, tzinfo=UTC)
    assert checks.expected_base_date(jst_1730, TSE) == date(2026, 11, 27)
    sunday = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    assert checks.expected_base_date(sunday, TSE) == date(2026, 11, 27)


def test_expected_base_date_nyse_uses_previous_us_session():
    # 火 09:00 JST → 米国の月曜の終値まで
    tue = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    assert checks.expected_base_date(tue, NYSE) == date(2026, 11, 30)
    # 金 07:30 JST → 木曜はまだ載っていないとみなし、水曜。11/26 は感謝祭で休場
    fri_early = datetime(2026, 11, 26, 22, 30, tzinfo=UTC)
    assert checks.expected_base_date(fri_early, NYSE) == date(2026, 11, 25)


def test_clean_report_has_no_problems():
    row = checks.check_report(_report())
    assert row["stale_input"] is False
    assert row["stance_missing"] is False
    assert row["disclaimer_missing"] is False
    assert row["number_mismatch"] is False
    assert checks.problems(row) == []


def test_flags_stale_base_date_missing_stance_and_disclaimer():
    row = checks.check_report(
        _report(input_status={"base_date": "2026-11-25"}, stance=None, report_text="P10: 3300\n本文のみ")
    )
    assert row["stale_input"] and row["stance_missing"] and row["disclaimer_missing"]
    texts = checks.problems(row)
    assert any("基準日が古い" in t and "2026-11-25" in t for t in texts)
    assert "最後の行の判断を読み取れない" in texts and "免責文がない" in texts


def test_disclaimer_not_required_without_bands():
    row = checks.check_report(_report(forecast_bands=None, report_text="総合判断: 中立 / 確信度: 中"))
    assert row["disclaimer_missing"] is None


def test_number_mismatch_beyond_one_percent():
    text = f"起点価格（現在値）: 3577.00\nP10: 3300\nP90: 3990.5\n{DISCLAIMER}"
    found = checks.number_mismatches(text, {"10": 3300.0, "90": 3850.0}, 3577.0)
    assert found == [{"item": "P90", "text": 3990.5, "stored": 3850.0}]
    # 1% 以内の丸めは食い違いにしない
    assert checks.number_mismatches("P10: 3,320", {"10": 3300.0}, None) == []
    assert checks.number_mismatches("起点価格: 3700", None, 3577.0)[0]["item"] == "base_close"


def test_number_mismatch_ignores_band_labels_as_values():
    bands = {"10": 1200.0, "50": 1350.0, "90": 1500.0}
    # 「P10 と P90」の P90 の 90 を P10 の値と読まない
    assert checks.number_mismatches("P10 と P90 はそれぞれ 1,200 円と 1,500 円", bands, None) == []
    assert checks.number_mismatches("P10・P50・P90 は 1,200・1,350・1,500 円", bands, None) == []
    # 本当の食い違いは引き続き拾う
    found = checks.number_mismatches("P10 と P90 の幅は広い。P10: 1,000 円", bands, None)
    assert found == [{"item": "P10", "text": 1000.0, "stored": 1200.0}]


def test_number_mismatch_skips_parenthesized_note_after_label():
    bands = {"10": 3300.0}
    # 名前の直後の括弧内の数字 (全角・半角) は値と読まない
    assert checks.number_mismatches("P10（下位10%）: 3,300", bands, None) == []
    assert checks.number_mismatches("P10 (下位10%): 3,300", bands, None) == []
    found = checks.number_mismatches("P10（下位10%）: 3,000", bands, None)
    assert found == [{"item": "P10", "text": 3000.0, "stored": 3300.0}]
    assert checks.number_mismatches("P10 (下位10%): 3,000", bands, None)[0]["text"] == 3000.0


def test_number_mismatch_ignores_relative_quantities():
    # 実際のレポート (8750.T) で誤報になった書き方。率・幅・括弧内の値のあとの別の数字は値と読まない
    bands = {"10": 1748.47, "50": 1933.73, "75": 2043.0, "90": 2144.55}
    base = 1896.70
    text = (
        "| 現在値 | 1,896.70 | — |\n"
        "  - 1,922.71（期間高値）。現在値から約1.4%上です。\n"
        "| モンテカルロの中央値 | 現在値比 約+2%（小幅な上昇） |\n"
        "起点は現在値の 1,896.70 です。\n"
        "| P10 | 1,748.47 | 約 −7.8% |\n"
        "- P50 から P90 までの幅（約211円）は、P10 から P50 までの幅（約185円）より広い。\n"
        "- 50%の確率で収まる範囲（P25〜P75）は 1,828.72〜2,043.00\n"
        "- P10（1,748.47）は SMA50（約1,777）を下回ります\n"
    )
    assert checks.number_mismatches(text, bands, base) == []
    # 率のあとでも、ラベルに結び付いた本当の食い違いは拾う
    assert checks.number_mismatches("現在値から約1.4%上。起点価格: 1,700 円", None, base)[0]["text"] == 1700.0
    assert checks.number_mismatches("P10（1,600.00）は SMA50 を下回る", bands, None)[0]["text"] == 1600.0


def test_base_price_reads_only_numbers_right_after_the_label():
    # 段 3 の E2E (4063.T・9432.T) で誤報になった書き方。ラベルのあとに文が続く所の数字は起点価格ではない
    assert checks.number_mismatches("| SMA20 | 5,674 | 現在値が**上**（+305円） |", None, 5979.0) == []
    assert checks.number_mismatches("現在値はSMA20、EMA20、SMA50をすべて上回っています。", None, 173.5) == []
    assert checks.number_mismatches("現在値 ÷ EPS ≒ 15.1倍で、PERと整合している", None, 173.5) == []
    # ラベルの直後 (区切り・括弧・「は」「約」・太字だけを挟む) の値は読む
    ok = (
        "（現在値 5,979円）\n| 現在値 | 5,979.00 | ― |\n起点価格：5,979.00円\n"
        "現在値（5,979.00円）とほぼ同じ\n起点価格5979円\n現在値は約 **5,979円**\n"
    )
    assert checks.number_mismatches(ok, None, 5979.0) == []
    for text in ("起点価格：6,500.00円", "現在値（6,500円）", "現在値は約 **6,500円**", "起点価格173.50円"):
        found = checks.number_mismatches(text, None, 5979.0)
        assert found and found[0]["item"] == "base_close", text


def test_parse_created_at_assumes_utc():
    assert checks.parse_created_at("2026-11-27 08:30:00") == datetime(2026, 11, 27, 8, 30, tzinfo=UTC)
    assert checks.parse_created_at("bad") is None
