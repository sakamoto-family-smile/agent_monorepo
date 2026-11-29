"""取引所の営業日と、マクロの予定 (PROPOSAL-0018 §4.6)。

営業日の数え方は stock-analysis-agent の `app/agents/market_calendar.py` と同じにする
(エージェントが予測帯の最終日を決め、ここで採点日を決めるため)。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from functools import lru_cache
from importlib import resources

import holidays

TSE = "TSE"
NYSE = "NYSE"


def market_for_ticker(ticker: str) -> str:
    return TSE if ticker.upper().endswith(".T") else NYSE


@lru_cache(maxsize=64)
def _holidays(market: str, year: int) -> frozenset[date]:
    if market == TSE:
        days = set(holidays.country_holidays("JP", years=year))
        days.update({date(year, 1, 2), date(year, 1, 3), date(year, 12, 31)})
        return frozenset(days)
    if market == NYSE:
        return frozenset(holidays.financial_holidays("NYSE", years=year))
    raise ValueError(f"unknown market: {market}")


def is_business_day(day: date, market: str = TSE) -> bool:
    return day.weekday() < 5 and day not in _holidays(market, day.year)


def add_business_days(start: date, count: int, market: str = TSE) -> date:
    """``start`` の翌日から数えて ``count`` 営業日目の日付。"""
    cursor = start
    seen = 0
    while seen < count:
        cursor += timedelta(days=1)
        if is_business_day(cursor, market):
            seen += 1
    return cursor


@lru_cache(maxsize=1)
def macro_events() -> tuple[tuple[date, str], ...]:
    """日銀会合・FOMC の結果公表日 (2 日目)。年に 1 回 `resources/macro_events.json` に足す。"""
    raw = json.loads(resources.files("llm_eval.resources").joinpath("macro_events.json").read_text())
    events = [(date.fromisoformat(d), kind) for kind, days in raw["events"].items() for d in days]
    return tuple(sorted(events))


def macro_events_between(start: date, end: date) -> list[str]:
    """``start`` より後、``end`` 以前のマクロの予定 (例: ``["BOJ 2026-12-18"]``)。"""
    return [f"{kind} {d.isoformat()}" for d, kind in macro_events() if start < d <= end]
