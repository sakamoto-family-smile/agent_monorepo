"""取引所の営業日 (PROPOSAL-0018)。"""

from __future__ import annotations

from datetime import date

from agents.market_calendar import NYSE, TSE, is_business_day, market_for_ticker, next_business_days


def test_market_is_chosen_by_ticker_suffix():
    assert market_for_ticker("7203.T") == TSE
    assert market_for_ticker("7203.t") == TSE
    assert market_for_ticker("AAPL") == NYSE


def test_tse_skips_weekends_national_holidays_and_year_end():
    assert not is_business_day(date(2026, 11, 28), TSE)  # 土曜
    assert not is_business_day(date(2026, 11, 23), TSE)  # 勤労感謝の日
    assert not is_business_day(date(2026, 9, 22), TSE)  # 国民の休日 (敬老の日と秋分の日の間)
    for d in (date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3)):
        assert not is_business_day(d, TSE)
    assert is_business_day(date(2026, 11, 24), TSE)
    assert is_business_day(date(2026, 12, 30), TSE)  # 大納会


def test_nyse_uses_its_own_holidays():
    assert not is_business_day(date(2026, 11, 26), NYSE)  # Thanksgiving
    assert is_business_day(date(2026, 11, 23), NYSE)  # 日本の祝日は関係ない


def test_next_business_days_across_year_end():
    days = next_business_days(date(2026, 12, 29), 3, TSE)
    assert days == [date(2026, 12, 30), date(2027, 1, 4), date(2027, 1, 5)]
