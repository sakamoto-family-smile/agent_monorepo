from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from llm_eval.calendar import TSE, is_business_day
from llm_eval.db import make_engine
from llm_eval.prices import Actions


def business_days(start: date, end: date, market: str = TSE) -> list[date]:
    out, d = [], start
    while d <= end:
        if is_business_day(d, market):
            out.append(d)
        d += timedelta(days=1)
    return out


def random_walk(days: list[date], start: float, daily_rets: np.ndarray) -> pd.Series:
    values = start * np.cumprod(np.concatenate([[1.0], 1 + daily_rets[1:]]))
    return pd.Series(values, index=days)


@dataclass
class FakeData:
    series: dict[str, pd.Series]
    earnings: dict[str, list[date] | None] = field(default_factory=dict)
    acts: dict[str, Actions] = field(default_factory=dict)

    def closes(self, ticker: str, start: date, end: date) -> pd.Series:
        s = self.series.get(ticker)
        if s is None:
            return pd.Series(dtype=float)
        return s[(s.index >= start) & (s.index <= end)]

    def earnings_dates(self, ticker: str) -> list[date] | None:
        return self.earnings.get(ticker)

    def actions(self, ticker: str, start: date, end: date) -> Actions:
        return self.acts.get(ticker, Actions())


@pytest.fixture
def engine(tmp_path):
    return make_engine(f"sqlite:///{tmp_path / 'eval.db'}")
