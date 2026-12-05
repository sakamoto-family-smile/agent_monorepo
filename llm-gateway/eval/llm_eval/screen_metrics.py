"""多段の絞り込みの採点の統計 (PROPOSAL-0020 §4.4)。外部に触れない純粋な関数だけを置く。"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np
import pandas as pd

# 上位・下位の割合 (10%)
DECILE = 0.1
# IC を計算するのに要る銘柄数
MIN_NAMES = 30


def rank_ic(score: pd.Series, ret: pd.Series, min_names: int = MIN_NAMES) -> float | None:
    """点数とリターンの順位相関 (Spearman)。scipy を入れないので、順位を取ってから相関を取る。"""
    df = pd.concat({"s": score, "r": ret}, axis=1).dropna()
    if len(df) < min_names or df["s"].nunique() < 2 or df["r"].nunique() < 2:
        return None
    return float(np.corrcoef(df["s"].rank(), df["r"].rank())[0, 1])


def cross_section(score: pd.Series, excess: pd.Series, selected: pd.Series | None = None) -> dict:
    """1 回分 (1 つの基準日) の指標。``excess`` は TOPIX 比の超過リターン。"""
    df = pd.concat({"s": score, "x": excess}, axis=1).dropna()
    out: dict = {"n": len(df), "ic": rank_ic(df["s"], df["x"])}
    if len(df) < MIN_NAMES:
        return {**out, "top_decile_excess": None, "bottom_decile_excess": None, "top_bottom": None,
                "selected_excess": None, "universe_excess": None}
    k = max(1, round(len(df) * DECILE))
    ordered = df.sort_values("s", ascending=False)
    mean = float(df["x"].mean())
    top = float(ordered["x"].iloc[:k].mean())
    bottom = float(ordered["x"].iloc[-k:].mean())
    sel = None
    if selected is not None:
        picked = df.index.intersection(selected[selected.astype(bool)].index)
        if len(picked):
            sel = float(df.loc[picked, "x"].mean()) - mean
    return {
        **out,
        "top_decile_excess": top - mean,
        "bottom_decile_excess": bottom - mean,
        "top_bottom": top - bottom,
        "selected_excess": sel,
        "universe_excess": mean,
    }


def hac_mean(values: Sequence[float | None], lags: int) -> dict:
    """平均と、Newey–West の分散で求めた 95% 信頼区間。

    21 営業日先のリターンを毎週の回で採点すると、隣り合う回の期間が重なって値が似る。
    ふつうの標準誤差では区間が狭く出すぎるので、``lags`` 回先までの自己共分散を足す。
    """
    x = np.asarray([v for v in values if v is not None and not math.isnan(v)], dtype=float)
    n = len(x)
    if n < 2:
        return {"n": n, "mean": float(x.mean()) if n else None, "ci95": [None, None], "t": None}
    d = x - x.mean()
    var = float(d @ d) / n
    for lag in range(1, min(lags, n - 1) + 1):
        w = 1 - lag / (lags + 1)
        var += 2 * w * float(d[lag:] @ d[:-lag]) / n
    se = math.sqrt(max(var, 0.0) / n)
    mean = float(x.mean())
    return {
        "n": n,
        "mean": mean,
        "ci95": [mean - 1.96 * se, mean + 1.96 * se],
        "t": mean / se if se > 0 else None,
    }


# 段 2 の群 (段 1 の上位・対照) の中の IC に要る銘柄数 (対照は 20 銘柄ほどしかない)
MIN_GROUP_NAMES = 10
# 段 2 の上位 10 と同じく、比べる段 1 の上位も同じ業種を 3 銘柄まで
STAGE2_PER_SECTOR = 3


def _top_by(score: pd.Series, sectors: pd.Series, n: int, per_sector: int) -> list[str]:
    picked: list[str] = []
    counts: dict[str, int] = {}
    for t in score.dropna().sort_values(ascending=False, kind="stable").index:
        sector = str(sectors.get(t) or "不明")
        if counts.get(sector, 0) >= per_sector:
            continue
        picked.append(t)
        counts[sector] = counts.get(sector, 0) + 1
        if len(picked) >= n:
            break
    return picked


def _mean(x: pd.Series) -> float | None:
    return float(x.mean()) if len(x) else None


def stage2_lift(snaps: pd.DataFrame, excess: pd.Series) -> dict:
    """段 2 が段 1 に上乗せしているか (PROPOSAL-0020 §4.4)。``snaps`` は銘柄が index で、
    ``score``・``selected``・``control``・``sector33``・``stage1_score`` の列を持つ。

    - ``ic_top`` / ``ic_control``: 段 1 の上位・対照の群の中での段 2 の点数の IC。``ic_within`` は件数の重みの平均
      (段 1 の順位で層に分けた中の IC。段 1 の点数で説明できる分を除いた上乗せの目安)
    - ``stage1_ic``: 同じ候補での段 1 の点数の IC (比べる相手)
    - ``picked_excess`` / ``stage1_pick_excess``: 段 2 の上位と、段 1 の順位だけで同じ数を選んだ場合の超過 (候補の平均との差)。
      ``lift`` はその差
    - ``control_gap``: 段 1 の上位の群 − 対照の群 (段 1 の効き)
    """
    df = snaps.join(excess.rename("x"), how="inner")
    df = df[df["x"].notna()]
    if df.empty:
        return {}
    control = df["control"].astype(bool)
    top, ctrl = df[~control], df[control]
    out: dict = {
        "n_top": len(top),
        "n_control": len(ctrl),
        "ic_top": rank_ic(top["score"], top["x"], MIN_GROUP_NAMES),
        "ic_control": rank_ic(ctrl["score"], ctrl["x"], MIN_GROUP_NAMES),
        "stage1_ic": rank_ic(df["stage1_score"], df["x"], MIN_GROUP_NAMES),
    }
    parts = [(v, n) for v, n in ((out["ic_top"], len(top)), (out["ic_control"], len(ctrl))) if v is not None]
    out["ic_within"] = sum(v * n for v, n in parts) / sum(n for _, n in parts) if parts else None
    mean = float(df["x"].mean())
    picked = df[df["selected"].astype(bool)]
    out["picked_excess"] = None if picked.empty else float(picked["x"].mean()) - mean
    base = _top_by(top["stage1_score"], top["sector33"], len(picked), STAGE2_PER_SECTOR) if len(picked) else []
    out["stage1_pick_excess"] = float(df.loc[base, "x"].mean()) - mean if base else None
    out["lift"] = (
        out["picked_excess"] - out["stage1_pick_excess"]
        if out["picked_excess"] is not None and out["stage1_pick_excess"] is not None
        else None
    )
    t, c = _mean(top["x"]), _mean(ctrl["x"])
    out["control_gap"] = t - c if t is not None and c is not None else None
    return out


def stage3_lift(snaps: pd.DataFrame, excess: pd.Series) -> dict:
    """段 3 の詳細レポートが段 2 に上乗せしているか (PROPOSAL-0020 §4.4)。``snaps`` は銘柄が index で、
    ``score`` (判断の点数。強気 +1・中立 0・弱気 −1 に確信度の重み)・``control`` と、あれば ``stage2_score``・``b3_score`` の列を持つ。

    - ``ic_all``: 15 件全体での判断の点数の IC。``b3_ic``: 候補の順位付け (B3) の IC。``stage2_ic``: 同じ候補での段 2 の点数の IC
    - ``picked_excess``: 段 2 の上位を 0019 の long_only の決まり (強気だけを確信度の重みで買い、残りは TOPIX) で持った超過。
      ``stage2_excess`` は段 2 の上位をそのまま等しい重みで買った超過。``lift`` はその差
    - ``control_gap``: 段 2 の上位 − 対照 (段 2 の効き)。``stance_gap``: 強気 − 弱気 (15 件全体)
    """
    df = snaps.join(excess.rename("x"), how="inner")
    df = df[df["x"].notna()]
    if df.empty:
        return {}
    control = df["control"].astype(bool)
    top, ctrl = df[~control], df[control]

    def _ic(column: str) -> float | None:
        return rank_ic(df[column], df["x"], MIN_GROUP_NAMES) if column in df.columns else None

    out: dict = {
        "n_top": len(top),
        "n_control": len(ctrl),
        "ic_all": _ic("score"),
        "b3_ic": _ic("b3_score"),
        "stage2_ic": _ic("stage2_score"),
    }
    if len(top):
        weight = top["score"].fillna(0.0).clip(lower=0.0)
        out["picked_excess"] = float((weight * top["x"]).mean())
        out["stage2_excess"] = float(top["x"].mean())
        out["lift"] = out["picked_excess"] - out["stage2_excess"]
    else:
        out.update(picked_excess=None, stage2_excess=None, lift=None)
    t, c = _mean(top["x"]), _mean(ctrl["x"])
    out["control_gap"] = t - c if t is not None and c is not None else None
    bull, bear = _mean(df.loc[df["score"] > 0, "x"]), _mean(df.loc[df["score"] < 0, "x"])
    out["stance_gap"] = bull - bear if bull is not None and bear is not None else None
    return out
