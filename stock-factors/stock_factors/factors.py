"""段 1 の値動きの因子と点数 (PROPOSAL-0020 §3.2「数値の段の因子（版 1）」)。

因子はどれも「高いほど良い」向きにそろえ、業種の中で順位にして等しい重みで平均する。
重みや因子を変えたら ``VERSION`` を上げる (版ごとに採点を分けるため)。

| 因子 | 定義 |
|---|---|
| momentum_12_1 | 12 か月前 (252 営業日前) から 1 か月前 (21 営業日前) までのリターン |
| reversal_1m | 直近 1 か月 (21 営業日) のリターンの符号を反対にしたもの (短期の反転) |
| high_52w | 終値の、52 週 (252 営業日) の高値からの距離 (0 が高値、負ほど離れている) |
| low_vol_60d | 60 営業日の日次の対数リターンの標準偏差の符号を反対にしたもの (低いほど良い) |
| volume_trend | 直近 20 営業日の平均出来高 ÷ 直近 120 営業日の平均出来高 の対数 |
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd

VERSION = "s1-v1"

FACTOR_NAMES = ("momentum_12_1", "reversal_1m", "high_52w", "low_vol_60d", "volume_trend")

YEAR = 252
MONTH = 21
VOL_WINDOW = 60
VOLUME_SHORT, VOLUME_LONG = 20, 120
# 因子の計算に要る行数 (252 営業日前の終値 + 基準日)
MIN_HISTORY = YEAR + 1
# 基準日までの MIN_HISTORY 行のうち、終値がこれだけそろっていない銘柄は点数を付けない
MIN_OBSERVED = 230
# 休場・売買停止で欠けた終値は、この日数までは直前の値で埋める
FILL_LIMIT = 5
# 点数に要る因子の数
MIN_FACTORS = 3
# ``score_factors`` の ``neutral`` の因子で、値がないときに使う順位 (業種の真ん中)
NEUTRAL_RANK = 0.5
# 業種の銘柄がこれより少なければ、その業種どうしをまとめて順位を付ける
MIN_SECTOR_SIZE = 5
# 前後 11 日の中央値からこれ以上離れた終値は、取得元の誤り (分割の調整漏れなど) として除く
# (llm-eval の採点 `llm_eval/prices.py` と同じ決まり)
OUTLIER_WINDOW = 11
OUTLIER_RATIO = (0.6, 1.6)


def clean_closes(close: pd.DataFrame) -> pd.DataFrame:
    """取得元の誤りとみられる終値を NaN にする。"""
    median = close.rolling(OUTLIER_WINDOW, center=True, min_periods=3).median()
    ratio = close / median
    bad = (ratio < OUTLIER_RATIO[0]) | (ratio > OUTLIER_RATIO[1])
    return close.mask(bad)


def compute_factors(close: pd.DataFrame, volume: pd.DataFrame) -> pd.DataFrame:
    """最終行の日付を基準日とした因子。index は銘柄、列は ``FACTOR_NAMES``。足りなければ NaN。

    ``close`` は調整後の終値、``volume`` は出来高。どちらも index が日付 (昇順)、列が銘柄。
    """
    tickers = close.columns
    if len(close) < MIN_HISTORY:
        return pd.DataFrame(np.nan, index=tickers, columns=list(FACTOR_NAMES))
    window = close.iloc[-MIN_HISTORY:]
    observed = window.notna().sum(axis=0)
    c = window.ffill(limit=FILL_LIMIT)
    last = c.iloc[-1]
    month_ago = c.iloc[-1 - MONTH]
    year_ago = c.iloc[-1 - YEAR]
    log_ret = np.log(c.iloc[-VOL_WINDOW - 1 :]).diff().iloc[1:]
    v = volume.reindex(columns=tickers).iloc[-VOLUME_LONG:]
    v_short = v.iloc[-VOLUME_SHORT:].mean(axis=0)
    v_long = v.mean(axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = pd.DataFrame(
            {
                "momentum_12_1": month_ago / year_ago - 1,
                "reversal_1m": -(last / month_ago - 1),
                "high_52w": last / c.iloc[-YEAR:].max(axis=0) - 1,
                "low_vol_60d": -log_ret.std(axis=0),
                "volume_trend": np.log(v_short / v_long),
            }
        )
    out = out.replace([np.inf, -np.inf], np.nan)
    out.loc[observed < MIN_OBSERVED] = np.nan
    return out[list(FACTOR_NAMES)]


def _groups(index: pd.Index, sectors: pd.Series) -> pd.Series:
    groups = sectors.reindex(index).fillna("不明").astype(str)
    sizes = groups.map(groups.value_counts())
    return groups.where(sizes >= MIN_SECTOR_SIZE, "_small")


def score_factors(
    factors: pd.DataFrame, sectors: pd.Series, neutral: Iterable[str] = ()
) -> pd.DataFrame:
    """因子を業種の中で 0〜1 の順位にし、等しい重みで平均して ``score`` にする。

    返す DataFrame は各因子の順位 (列名は因子名) と ``score``・``rank`` (1 が最上位)・``n_factors``
    (値のあった因子の数) を持つ。因子が ``MIN_FACTORS`` 個そろわない銘柄は点数なし (NaN)。

    ``neutral`` に挙げた因子は、値がなければ中立の順位 ``NEUTRAL_RANK`` で埋めてから平均する
    (版 2 の決算の因子。決算の数字のない銘柄が値動きの因子だけの平均で上位に浮かないように)。
    埋めるかどうかは点数を付けられるかに関係しない (そろっているかは埋める前の数で決める)。
    値のそろった銘柄の順位と点数は、埋めても変わらない。
    """
    ranks = factors.groupby(_groups(factors.index, sectors)).rank(pct=True)
    n_factors = ranks.notna().sum(axis=1)
    enough = n_factors >= MIN_FACTORS
    cols = [c for c in neutral if c in ranks.columns]
    if cols:
        ranks[cols] = ranks[cols].fillna(NEUTRAL_RANK)
    score = ranks.mean(axis=1, skipna=True).where(enough)
    out = ranks.copy()
    out["score"] = score
    out["rank"] = score.rank(ascending=False, method="first")
    out["n_factors"] = n_factors
    return out


def select_top(score: pd.Series, sectors: pd.Series, n: int, per_sector: int) -> list[str]:
    """点数の高い順に、同じ業種が ``per_sector`` 件を超えないよう ``n`` 銘柄を選ぶ。"""
    picked: list[str] = []
    counts: dict[str, int] = {}
    for ticker in score.dropna().sort_values(ascending=False).index:
        sector = str(sectors.get(ticker, "不明"))
        if counts.get(sector, 0) >= per_sector:
            continue
        picked.append(ticker)
        counts[sector] = counts.get(sector, 0) + 1
        if len(picked) >= n:
            break
    return picked
