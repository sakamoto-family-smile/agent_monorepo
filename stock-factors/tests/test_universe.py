import io

import numpy as np
import pandas as pd

from stock_factors import read_jpx_list, select_by_trading_value, to_ticker


def _jpx_xlsx() -> bytes:
    df = pd.DataFrame(
        {
            "日付": ["20261031"] * 4,
            "コード": ["7203", "130A", "1306", "9999"],
            "銘柄名": ["トヨタ自動車", "新コード", "ETF", "PRO"],
            "市場・商品区分": [
                "プライム（内国株式）",
                "グロース（内国株式）",
                "ETF・ETN",
                "PRO Market",
            ],
            "33業種コード": ["3700", "5250", "-", "-"],
            "33業種区分": ["輸送用機器", "情報・通信業", "-", "-"],
            "17業種コード": ["6", "10", "-", "-"],
            "17業種区分": ["自動車・輸送機", "情報通信・サービスその他", "-", "-"],
            "規模コード": ["1", "-", "-", "-"],
            "規模区分": ["TOPIX Core30", "-", "-", "-"],
        }
    )
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    return buf.getvalue()


def test_read_jpx_list_keeps_domestic_stocks_only():
    as_of, listings = read_jpx_list(_jpx_xlsx())
    assert as_of.isoformat() == "2026-10-31"
    assert [x.ticker for x in listings] == ["7203.T", "130A.T"]
    assert listings[0].market == "prime" and listings[0].sector33 == "輸送用機器"
    assert listings[1].market == "growth"


def test_to_ticker_uppercases_alphanumeric_codes():
    assert to_ticker(" 130a ") == "130A.T"


def test_select_by_trading_value_orders_and_drops_sparse():
    idx = pd.bdate_range("2026-01-01", periods=30)
    close = pd.DataFrame({"A": 100.0, "B": 200.0, "C": 50.0}, index=idx)
    volume = pd.DataFrame({"A": 1000.0, "B": 1000.0, "C": 1e6}, index=idx)
    close.iloc[-10:, 1] = np.nan  # B は直近 20 日のうち 10 日しかない
    top = select_by_trading_value(close, volume, n=2)
    assert list(top.index) == ["C", "A"]
    assert top["A"] == 100_000.0
