"""取引所の営業日 (PROPOSAL-0018)。

予測帯の日付と、21 営業日後の採点日をそろえるために使う。
東証は土日・国民の祝日・年末年始 (12/31〜1/3) が休み。米国株は NYSE の休場日を使う。
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from typing import List

import holidays

TSE = "TSE"
NYSE = "NYSE"


def market_for_ticker(ticker: str) -> str:
    """東証の銘柄 (`7203.T`) は TSE、それ以外は NYSE として扱う。"""
    return TSE if ticker.upper().endswith(".T") else NYSE


@lru_cache(maxsize=64)
def _holidays(market: str, year: int) -> frozenset[date]:
    if market == TSE:
        days = set(holidays.country_holidays("JP", years=year))
        # 東証の年末年始休業 (1/1 は元日として祝日に含まれる)
        days.update({date(year, 1, 2), date(year, 1, 3), date(year, 12, 31)})
        return frozenset(days)
    if market == NYSE:
        return frozenset(holidays.financial_holidays("NYSE", years=year))
    raise ValueError(f"unknown market: {market}")


def is_business_day(day: date, market: str = TSE) -> bool:
    return day.weekday() < 5 and day not in _holidays(market, day.year)


def next_business_days(start: date, count: int, market: str = TSE) -> List[date]:
    """``start`` の翌日から数えて ``count`` 営業日分の日付。"""
    out: List[date] = []
    cursor = start
    while len(out) < count:
        cursor += timedelta(days=1)
        if is_business_day(cursor, market):
            out.append(cursor)
    return out
