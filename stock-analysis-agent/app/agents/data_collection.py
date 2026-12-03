import logging
from datetime import date, timedelta
from typing import Optional, List, Dict, Any

import yfinance as yf
import pandas as pd

from models.stock import OHLCVData, FundamentalData
from services.database import get_cached_price, set_cached_price

logger = logging.getLogger(__name__)


async def fetch_ohlcv(ticker: str, period: str = "3mo") -> List[OHLCVData]:
    """Fetch OHLCV data with caching."""
    cached = await get_cached_price(ticker, period)
    if cached:
        logger.debug("Cache hit for %s period=%s", ticker, period)
        return [OHLCVData(**item) for item in cached]

    try:
        tk = yf.Ticker(ticker)
        df = tk.history(period=period)
        if df.empty:
            logger.warning("No OHLCV data for %s", ticker)
            return []

        records = []
        for date, row in df.iterrows():
            records.append(OHLCVData(
                date=str(date.date()),
                open=round(float(row["Open"]), 4),
                high=round(float(row["High"]), 4),
                low=round(float(row["Low"]), 4),
                close=round(float(row["Close"]), 4),
                volume=int(row["Volume"]),
            ))

        # Cache the result
        await set_cached_price(ticker, period, [r.model_dump() for r in records])
        return records
    except Exception as e:
        logger.error("Failed to fetch OHLCV for %s: %s", ticker, e)
        return []


# yfinance の period を、基準日からさかのぼる日数にする (過去の日付の分析用)
_PERIOD_DAYS = {"1mo": 31, "3mo": 92, "6mo": 183, "1y": 366, "2y": 731, "5y": 1827}


async def fetch_ohlcv_as_of(ticker: str, period: str, as_of: date) -> List[OHLCVData]:
    """基準日 ``as_of`` までの OHLCV (過去の日付の分析、PROPOSAL-0020 §4.5.1)。基準日より後の行は入れない。

    キャッシュは使わない (期間が回ごとに違うため)。価格は今の時点の調整後の値 (後の分割・配当で調整される)。
    """
    start = as_of - timedelta(days=_PERIOD_DAYS.get(period, 92))
    try:
        df = yf.Ticker(ticker).history(start=start.isoformat(), end=(as_of + timedelta(days=1)).isoformat())
    except Exception as e:
        logger.error("Failed to fetch OHLCV for %s as of %s: %s", ticker, as_of, e)
        return []
    if df is None or df.empty:
        logger.warning("No OHLCV data for %s as of %s", ticker, as_of)
        return []
    records = []
    for ts, row in df.iterrows():
        if ts.date() > as_of:
            continue
        records.append(OHLCVData(
            date=str(ts.date()),
            open=round(float(row["Open"]), 4),
            high=round(float(row["High"]), 4),
            low=round(float(row["Low"]), 4),
            close=round(float(row["Close"]), 4),
            volume=int(row["Volume"]),
        ))
    return records


async def fetch_fundamentals(ticker: str) -> Optional[FundamentalData]:
    """Fetch fundamental data from yfinance."""
    try:
        tk = yf.Ticker(ticker)
        info = tk.info
        if not info:
            return None

        return FundamentalData(
            pe_ratio=_safe_float(info.get("trailingPE")),
            pb_ratio=_safe_float(info.get("priceToBook")),
            market_cap=_safe_float(info.get("marketCap")),
            dividend_yield=_safe_float(info.get("dividendYield")),
            revenue=_safe_float(info.get("totalRevenue")),
            net_income=_safe_float(info.get("netIncomeToCommon")),
            eps=_safe_float(info.get("trailingEps")),
            debt_to_equity=_safe_float(info.get("debtToEquity")),
            roe=_safe_float(info.get("returnOnEquity")),
            sector=info.get("sector"),
            industry=info.get("industry"),
        )
    except Exception as e:
        logger.error("Failed to fetch fundamentals for %s: %s", ticker, e)
        return None


def _safe_float(value) -> Optional[float]:
    """Safely convert to float."""
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None
