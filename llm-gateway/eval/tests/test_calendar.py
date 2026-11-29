from datetime import date

from llm_eval import calendar


def test_add_business_days_skips_tse_holiday():
    # 2026-11-23 (月) は勤労感謝の日
    assert calendar.add_business_days(date(2026, 11, 20), 1) == date(2026, 11, 24)
    assert calendar.add_business_days(date(2026, 11, 20), 3) == date(2026, 11, 26)


def test_matches_agent_forecast_end_date():
    # PR1 の実分析: 基準日 11/27 の 21 営業日先は 12/28 (年末の 12/31 は休場だが範囲外)
    assert calendar.add_business_days(date(2026, 11, 27), 21) == date(2026, 12, 28)


def test_tse_new_year_closure():
    assert calendar.add_business_days(date(2026, 12, 30), 1) == date(2027, 1, 4)


def test_nyse_skips_thanksgiving():
    assert calendar.add_business_days(date(2026, 11, 25), 1, calendar.NYSE) == date(2026, 11, 27)


def test_market_for_ticker():
    assert calendar.market_for_ticker("6702.T") == calendar.TSE
    assert calendar.market_for_ticker("AAPL") == calendar.NYSE


def test_macro_events_between_excludes_start_includes_end():
    assert calendar.macro_events_between(date(2026, 12, 9), date(2026, 12, 18)) == ["BOJ 2026-12-18"]
    assert calendar.macro_events_between(date(2026, 12, 8), date(2026, 12, 9)) == ["FOMC 2026-12-09"]
    assert calendar.macro_events_between(date(2026, 11, 1), date(2026, 11, 30)) == []
