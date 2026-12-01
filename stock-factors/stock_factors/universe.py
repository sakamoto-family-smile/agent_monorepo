"""ユニバース: JPX の上場銘柄一覧と、売買代金での絞り込み (PROPOSAL-0020 §3.2)。

JPX は毎月、全上場銘柄の一覧を公開している (https://www.jpx.co.jp/markets/statistics-equities/misc/01.html)。
列は 日付 / コード / 銘柄名 / 市場・商品区分 / 33業種コード / 33業種区分 / 17業種コード / 17業種区分 / 規模コード / 規模区分。
ここではプライム・スタンダード・グロースの内国株式だけを使う (ETF・REIT・PRO Market・外国株式は除く)。
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd

JPX_LIST_URL = (
    "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx"
)

MARKETS = {
    "プライム（内国株式）": "prime",
    "スタンダード（内国株式）": "standard",
    "グロース（内国株式）": "growth",
}

# 平均売買代金の窓と、窓の中で必要な日数 (売買停止などで欠けた銘柄を除く)
VALUE_WINDOW = 20
VALUE_MIN_DAYS = 15


@dataclass(frozen=True)
class Listing:
    code: str  # 証券コード (例: 7203、130A)
    ticker: str  # yfinance の記号 (例: 7203.T)
    name: str
    market: str  # prime / standard / growth
    sector33: str
    sector17: str


def to_ticker(code: str) -> str:
    return f"{code.strip().upper()}.T"


def parse_jpx_frame(df: pd.DataFrame) -> tuple[date | None, list[Listing]]:
    """一覧の DataFrame (全列を文字列で読んだもの) から、一覧の日付と内国株式の銘柄を取り出す。"""
    rows = df[df["市場・商品区分"].isin(MARKETS)]
    as_of = None
    if len(df) and pd.notna(df["日付"].iloc[0]):
        as_of = datetime.strptime(str(df["日付"].iloc[0]).strip()[:8], "%Y%m%d").date()
    listings = [
        Listing(
            code=str(r["コード"]).strip(),
            ticker=to_ticker(str(r["コード"])),
            name=str(r["銘柄名"]).strip(),
            market=MARKETS[r["市場・商品区分"]],
            sector33=str(r["33業種区分"]).strip(),
            sector17=str(r["17業種区分"]).strip(),
        )
        for _, r in rows.iterrows()
    ]
    return as_of, listings


def read_jpx_list(content: bytes) -> tuple[date | None, list[Listing]]:
    """JPX の一覧 (.xlsx のバイト列) を読む。"""
    df = pd.read_excel(io.BytesIO(content), dtype=str)
    return parse_jpx_frame(df)


def select_by_trading_value(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    n: int = 1000,
    window: int = VALUE_WINDOW,
    min_days: int = VALUE_MIN_DAYS,
) -> pd.Series:
    """最終行までの ``window`` 営業日の平均売買代金 (終値 × 出来高) の上位 ``n`` 銘柄。値の降順。"""
    value = (close * volume).iloc[-window:]
    avg = value.mean(axis=0, skipna=True).where(value.notna().sum(axis=0) >= min_days)
    avg = avg[avg > 0].dropna()
    return avg.sort_values(ascending=False).head(n)
