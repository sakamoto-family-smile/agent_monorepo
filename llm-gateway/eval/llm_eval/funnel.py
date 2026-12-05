"""多段の絞り込みの段ごとの上乗せ (PROPOSAL-0020 §4.4・§4.5 の C1・C2、PR5)。

採点した週の回から、同じ基準日の段 1・2・3 の上位の超過リターン (TOPIX 比、21 営業日、費用なし) を並べる。

- ``s1``: 段 1 の上位 20 (順位の上から) を等しい重みで持つ (0019 の ``funnel_s1``)
- ``s2``: 段 2 の上位 (印の付いた銘柄) を等しい重みで持つ (``funnel_s2``)
- ``s3``: 段 3 の上位を long_only の決まり (強気だけを確信度の重みで買い、残りは TOPIX) で持つ (``funnel_s3``)

段の上乗せ ``s2 − s1``・``s3 − s2`` を週ごとに並べ、毎週のぞいても誤りの確率が膨らまない区間 (C1) と、
「決めた幅 (``EVAL_FUNNEL_MARGIN``) より悪くない」かどうか (C2) を出す。費用込みの損益は仮想売買 (``llm-eval sim``) で見る。
"""

from __future__ import annotations

import json
import os
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.engine import Engine

from llm_eval import seqtest
from llm_eval.screen_db import screen_outcomes, screen_runs, screen_snapshots

STAGE1_TOP = 20
# 21 営業日先を毎週並べると約 4 週分重なる
OVERLAP_LAGS = 4
DEFAULT_MARGIN = 0.005  # 21 営業日で 0.5%
VERDICT_JA = {
    "better": "前の段を上回る",
    "not_worse": "前の段より悪くない",
    "worse": "前の段を下回る",
    "undecided": "まだ決められない",
}


def margin_from_env() -> float:
    raw = os.environ.get("EVAL_FUNNEL_MARGIN", "").strip()
    return float(raw) if raw else DEFAULT_MARGIN


def _stage_excess(stage: int, df: pd.DataFrame) -> float | None:
    """1 回分の、その段の上位の超過リターン (費用なし)。"""
    if df.empty:
        return None
    if stage == 1:
        top = df[df["rank"].notna()].sort_values("rank").head(STAGE1_TOP)
        return float(top["excess"].mean()) if len(top) else None
    top = df[df["selected"].astype(bool) & ~df["control"].astype(bool)]
    if top.empty:
        return None
    if stage == 2:
        return float(top["excess"].mean())
    weight = pd.to_numeric(top["score"], errors="coerce").fillna(0.0).clip(lower=0.0)
    return float((weight * top["excess"]).mean())


def weekly_series(engine: Engine) -> pd.DataFrame:
    """基準日ごとの段 1・2・3 の上位の超過リターンと、段の上乗せ ``d21`` (s2 − s1)・``d32`` (s3 − s2)。"""
    with engine.connect() as conn:
        runs = conn.execute(
            select(screen_runs.c.run_id, screen_runs.c.stage, screen_runs.c.base_date).where(
                screen_runs.c.status == "scored", screen_runs.c.week_end.is_(True)
            )
        ).all()
        if not runs:
            return pd.DataFrame(columns=["s1", "s2", "s3", "d21", "d32"])
        ids = [r.run_id for r in runs]
        rows = conn.execute(
            select(
                screen_snapshots.c.run_id,
                screen_snapshots.c.ticker,
                screen_snapshots.c.score,
                screen_snapshots.c.rank,
                screen_snapshots.c.selected,
                screen_snapshots.c.control,
                screen_outcomes.c.excess,
            )
            .join(
                screen_outcomes,
                (screen_outcomes.c.run_id == screen_snapshots.c.run_id)
                & (screen_outcomes.c.ticker == screen_snapshots.c.ticker),
            )
            .where(screen_snapshots.c.run_id.in_(ids))
        ).all()
    snaps = pd.DataFrame([dict(r._mapping) for r in rows])
    table: dict[Any, dict[str, float | None]] = {}
    for r in runs:
        part = snaps[snaps["run_id"] == r.run_id] if not snaps.empty else snaps
        value = _stage_excess(r.stage, part)
        if r.stage in (1, 2, 3) and value is not None:
            table.setdefault(r.base_date, {})[f"s{r.stage}"] = value
    df = pd.DataFrame.from_dict(table, orient="index").sort_index()
    for col in ("s1", "s2", "s3"):
        if col not in df.columns:
            df[col] = None
    df = df[["s1", "s2", "s3"]].astype(float)
    df["d21"] = df["s2"] - df["s1"]
    df["d32"] = df["s3"] - df["s2"]
    return df


def _lift(values: pd.Series, margin: float) -> dict[str, Any]:
    out = seqtest.confidence_sequence(values.dropna().tolist(), lags=OVERLAP_LAGS)
    out["noninferiority"] = seqtest.noninferiority(out, margin)
    return out


def summary(engine: Engine, margin: float | None = None) -> dict[str, Any]:
    """段ごとの平均と、段の上乗せの常に有効な区間 (C1)・負けていないかの判定 (C2)。"""
    margin = margin_from_env() if margin is None else margin
    df = weekly_series(engine)
    out: dict[str, Any] = {"weeks": len(df), "margin": margin}
    if df.empty:
        return out
    out["period"] = [df.index[0].isoformat(), df.index[-1].isoformat()]
    for col in ("s1", "s2", "s3"):
        vals = df[col].dropna()
        out[col] = {"n": len(vals), "mean": float(vals.mean()) if len(vals) else None}
    out["lift_s2_s1"] = _lift(df["d21"], margin)
    out["lift_s3_s2"] = _lift(df["d32"], margin)
    return out


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:+.2f}%"


def _interval(res: dict[str, Any]) -> str:
    lo, hi = res.get("cs") or [None, None]
    if lo is None:
        return f"{_pct(res.get('mean'))}（{res.get('n', 0)} 週、区間はまだ出ない）"
    return f"{_pct(res['mean'])}（常に有効な 95% 区間 {_pct(lo)}〜{_pct(hi)}、{res['n']} 週）"


def lines(result: dict[str, Any]) -> list[str]:
    """週次まとめに足す行。採点した週がなければ空。"""
    if not result.get("weeks"):
        return []
    margin = result.get("margin", DEFAULT_MARGIN)
    out = [
        "■ 多段の絞り込み: 段ごとの上乗せ（TOPIX 比・21 営業日・費用なし）",
        "平均: " + " / ".join(
            f"段 {i} {_pct((result.get(f's{i}') or {}).get('mean'))}" for i in (1, 2, 3)
        ),
    ]
    for key, label in (("lift_s2_s1", "段 2 − 段 1"), ("lift_s3_s2", "段 3 − 段 2")):
        res = result.get(key) or {}
        verdict = VERDICT_JA.get(res.get("noninferiority", "undecided"), "まだ決められない")
        out.append(f"{label}: {_interval(res)} → {verdict}（{margin * 100:.1f}% より悪くないかで判定）")
    return out


def dumps(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, default=str)
