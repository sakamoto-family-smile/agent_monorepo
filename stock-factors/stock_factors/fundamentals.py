"""段 1 の決算の因子 (PROPOSAL-0020 §3.2「数値の段の因子（版 1）」の割安さ・質・業績の変化。版 ``s1-v2``)。

決算の数字は EDINET の書類 (有価証券報告書・半期報告書・第 2 四半期報告書) から取り、**提出日の翌日から**
使う (提出日の引け後に出た書類を、その日の終値に使わないため)。1 通の書類だけで計算できるように、
半期・四半期の書類では「前期 1 年分 + 当期の累計 − 前年の同じ累計」で直近 12 か月の利益を出す。

| 因子 | 定義 |
|---|---|
| earnings_yield | 直近 12 か月の純利益 ÷ 時価総額 (PER の逆数) |
| book_yield | 自己資本 ÷ 時価総額 (PBR の逆数) |
| roe | 直近 12 か月の純利益 ÷ 自己資本 (自己資本が正のときだけ) |
| margin_change | 当期 (累計) の営業利益率 − 前年の同じ期間の営業利益率 |
| profit_growth | 当期 (累計) の営業利益の、前年の同じ期間からの伸び率 |

営業利益がない会社 (銀行など) は経常利益で代える。会社予想の修正は EDINET の書類にない (決算短信にある)
ので、版 2 には入れない。

時価総額 = (提出日の発行済株式数 − 自己株式) × 提出日より後の株式分割の倍率 × 終値。
終値は「今」を基準に分割だけを調整した値 (yfinance の分割調整済みの終値) を使う。分割の倍率は
提出日より後に効力が出た分割をすべて掛ける。毎日の点数では終値はその日の値なので、倍率は提出日から
その日までの分割になる。

規模 (``log_mcap``、時価総額の対数) は点数には入れず、個別部分の採点 (0020 §4.5 B1) の回帰で使う。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from stock_factors.factors import FACTOR_NAMES

VERSION_V2 = "s1-v2"

FUNDAMENTAL_FACTORS = ("earnings_yield", "book_yield", "roe", "margin_change", "profit_growth")
FACTOR_NAMES_V2 = (*FACTOR_NAMES, *FUNDAMENTAL_FACTORS)
SIZE = "log_mcap"

# 決算の期末からこれより古い書類は使わない (有報が遅れても次の書類までは届く長さ)
STALE_DAYS = 550
INTERIM = ("HY", "Q1", "Q2", "Q3")

# 書類から読む列 (EDINET の CSV の読み取り結果と同じ名前)
FILING_COLUMNS = (
    "ticker",
    "doc_id",
    "submit_date",
    "period_end",
    "period_kind",
    "net_sales",
    "operating_profit",
    "ordinary_profit",
    "net_profit",
    "prior_net_sales",
    "prior_operating_profit",
    "prior_ordinary_profit",
    "prior_net_profit",
    "prior_year_net_profit",
    "equity",
    "shares_issued",
    "treasury_shares",
)


def latest_filings(filings: pd.DataFrame, as_of: pd.Timestamp | str) -> pd.DataFrame:
    """``as_of`` の前日までに提出された、銘柄ごとの最新の書類。index は銘柄。

    同じ日に複数あれば期末の新しいほう。期末から ``STALE_DAYS`` 日を過ぎた書類は使わない。
    """
    as_of = pd.Timestamp(as_of)
    if filings.empty:
        return pd.DataFrame(columns=[c for c in FILING_COLUMNS if c != "ticker"])
    submit = pd.to_datetime(filings["submit_date"])
    period_end = pd.to_datetime(filings["period_end"])
    ok = (submit < as_of) & (period_end.isna() | (period_end >= as_of - pd.Timedelta(days=STALE_DAYS)))
    known = filings.loc[ok].assign(_submit=submit[ok], _end=period_end[ok])
    known = known.sort_values(["ticker", "_submit", "_end"])
    return known.groupby("ticker").tail(1).set_index("ticker").drop(columns=["_submit", "_end"])


def _col(frame: pd.DataFrame, name: str) -> pd.Series:
    if name in frame.columns:
        return pd.to_numeric(frame[name], errors="coerce")
    return pd.Series(np.nan, index=frame.index, dtype=float)


def ttm_net_profit(latest: pd.DataFrame) -> pd.Series:
    """直近 12 か月の純利益。有報は当期、半期・四半期は 前期 + 当期の累計 − 前年の同じ累計。"""
    current = _col(latest, "net_profit")
    interim = latest.get("period_kind", pd.Series("", index=latest.index)).isin(INTERIM)
    rolled = _col(latest, "prior_year_net_profit") + current - _col(latest, "prior_net_profit")
    return current.where(~interim, rolled)


def _operating(latest: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """当期と前年の同じ期間の営業利益。両方そろわなければ経常利益で代える。"""
    cur, prior = _col(latest, "operating_profit"), _col(latest, "prior_operating_profit")
    use_ordinary = cur.isna() | prior.isna()
    cur = cur.where(~use_ordinary, _col(latest, "ordinary_profit"))
    prior = prior.where(~use_ordinary, _col(latest, "prior_ordinary_profit"))
    return cur, prior


def split_factor_since(splits: pd.DataFrame, since: pd.Series) -> pd.Series:
    """銘柄ごとに、``since`` の日より後に効力が出た株式分割の倍率を掛け合わせたもの (分割がなければ 1)。

    ``splits`` は index が日付、列が銘柄、値が分割の倍率 (1 株を 2 株なら 2。分割のない日は 0 か NaN)。
    """
    out = pd.Series(1.0, index=since.index)
    if splits is None or splits.empty:
        return out
    for ticker, start in since.items():
        if ticker not in splits.columns or pd.isna(start):
            continue
        s = pd.to_numeric(splits[ticker], errors="coerce")
        s = s[(s.index > pd.Timestamp(start)) & (s > 0)]
        if len(s):
            out[ticker] = float(np.prod(s.to_numpy(dtype=float)))
    return out


def compute_fundamental_factors(
    latest: pd.DataFrame, price: pd.Series, split_since: pd.Series | None = None
) -> pd.DataFrame:
    """決算の因子と規模。index は ``price`` の銘柄、列は ``FUNDAMENTAL_FACTORS`` と ``SIZE``。

    ``latest`` は ``latest_filings`` の結果、``price`` は基準日の (分割を今の基準で調整した) 終値、
    ``split_since`` は ``split_factor_since`` の結果 (省けば分割なし)。足りない値は NaN。
    """
    tickers = price.index
    f = latest.reindex(tickers)
    split = (split_since if split_since is not None else pd.Series(1.0, index=tickers)).reindex(tickers).fillna(1.0)
    shares = _col(f, "shares_issued") - _col(f, "treasury_shares").fillna(0.0)
    mcap = shares * split * pd.to_numeric(price, errors="coerce")
    mcap = mcap.where(mcap > 0)
    profit = ttm_net_profit(f)
    equity = _col(f, "equity")
    sales, prior_sales = _col(f, "net_sales"), _col(f, "prior_net_sales")
    op, prior_op = _operating(f)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = pd.DataFrame(
            {
                "earnings_yield": profit / mcap,
                "book_yield": equity / mcap,
                "roe": (profit / equity).where(equity > 0),
                "margin_change": (op / sales.where(sales > 0)) - (prior_op / prior_sales.where(prior_sales > 0)),
                "profit_growth": (op - prior_op) / prior_op.abs().where(prior_op != 0),
                SIZE: np.log(mcap),
            },
            index=tickers,
        )
    return out.replace([np.inf, -np.inf], np.nan)
