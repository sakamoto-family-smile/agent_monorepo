"""多段の絞り込みの段 1 の点数の取り込みと、21 営業日後の採点 (PROPOSAL-0020 §4.4)。

    GET {AGENT_API_URL}/internal/screens?since_id=…  → screen_runs / screen_snapshots
    週の最後の営業日の回だけ、21 営業日後に採点する → screen_outcomes / screen_stats

毎日の回をすべて採点すると、21 営業日先が 20 回分重なって同じ情報を数えることになる。
週に 1 回に絞り、集計の信頼区間は重なり (約 4 回分) を見込んだ Newey–West で出す。
既定は無効 (``EVAL_SCREEN_ENABLED``)。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pandas as pd
from sqlalchemy import insert, select, update
from sqlalchemy.engine import Engine
from stock_factors import clean_closes
from stock_factors.fetch import download_bars

from llm_eval.calendar import TSE, add_business_days, is_business_day
from llm_eval.ingest import get_state, set_state
from llm_eval.prices import TOPIX
from llm_eval.screen_db import (
    screen_outcomes,
    screen_runs,
    screen_snapshots,
    screen_stats,
)
from llm_eval.screen_metrics import cross_section, hac_mean, rank_ic

log = logging.getLogger(__name__)

SINCE_KEY = "screen:since_id"
HORIZON = 21
# 毎週の回の 21 営業日先は約 4 回分重なる
OVERLAP_LAGS = 4
MAX_PAGES = 30
# 基準日・最終日の終値が欠けていたら、この日数までは直前の終値を使う
FILL_LIMIT = 3

Fetch = Callable[..., tuple[pd.DataFrame, pd.DataFrame]]


@dataclass(frozen=True)
class ScreenSettings:
    enabled: bool

    @classmethod
    def from_env(cls) -> ScreenSettings:
        raw = os.environ.get("EVAL_SCREEN_ENABLED", "")
        return cls(enabled=raw.strip().lower() in ("1", "true", "yes", "on"))


def is_week_end(day: date) -> bool:
    """``day`` の次の営業日が翌週以降なら、その週の最後の営業日。"""
    nxt = day + timedelta(days=1)
    while not is_business_day(nxt, TSE):
        nxt += timedelta(days=1)
    return nxt.isocalendar()[:2] != day.isocalendar()[:2]


def ingest_screens(engine: Engine, client: httpx.Client) -> int:
    """エージェントの内部 API から、新しい絞り込みの回を取り込む。取り込んだ回の数を返す。"""
    since = int(get_state(engine, SINCE_KEY, "0") or 0)
    n = 0
    for _ in range(MAX_PAGES):
        resp = client.get("/internal/screens", params={"since_id": since, "limit": 1})
        resp.raise_for_status()
        body = resp.json()
        runs = body.get("runs") or []
        if not runs:
            break
        for run in runs:
            _store_run(engine, run)
            n += 1
        since = int(body.get("next_since_id", since))
        set_state(engine, SINCE_KEY, str(since))
    return n


def _store_run(engine: Engine, run: dict[str, Any]) -> None:
    base = date.fromisoformat(run["base_date"])
    week_end = is_week_end(base)
    with engine.begin() as conn:
        if conn.execute(select(screen_runs.c.run_id).where(screen_runs.c.run_id == run["id"])).first():
            return
        conn.execute(
            insert(screen_runs).values(
                run_id=run["id"],
                stage=run["stage"],
                version=run["version"],
                base_date=base,
                end_date=add_business_days(base, HORIZON, TSE),
                universe_version=run.get("universe_version"),
                week_end=week_end,
                status="pending" if week_end else "skipped",
                note=None if week_end else "週の最後の営業日ではない",
                ingested_at=datetime.now(UTC),
            )
        )
        rows = [
            {
                "run_id": run["id"],
                "ticker": s["ticker"],
                "score": s.get("score"),
                "rank": s.get("rank"),
                "selected": bool(s.get("selected")),
                "control": bool(s.get("control")),
                "sector33": s.get("sector33"),
                "factors": json.dumps(s["factors"]) if s.get("factors") else None,
            }
            for s in run.get("scores") or []
        ]
        if rows:
            conn.execute(insert(screen_snapshots), rows)


def _close_on(close: pd.DataFrame, day: date) -> pd.Series | None:
    ts = pd.Timestamp(day)
    upto = close.loc[:ts]
    if upto.empty or (ts - upto.index[-1]).days > FILL_LIMIT + 2:
        return None
    return upto.ffill(limit=FILL_LIMIT).iloc[-1]


def score_run(engine: Engine, run: dict[str, Any], fetch: Fetch = download_bars) -> str:
    """1 回分を採点する。終値がまだ揃っていなければ ``pending`` のまま。状態を返す。"""
    with engine.connect() as conn:
        snaps = pd.DataFrame(
            [dict(r._mapping) for r in conn.execute(select(screen_snapshots).where(screen_snapshots.c.run_id == run["run_id"]))]
        )
    if snaps.empty:
        _set_status(engine, run["run_id"], "error", "点数がない")
        return "error"
    snaps = snaps.set_index("ticker")
    close, _ = fetch(
        [*snaps.index, TOPIX], run["base_date"] - timedelta(days=10), run["end_date"] + timedelta(days=3)
    )
    if close.empty or TOPIX not in close.columns:
        return "pending"
    close = clean_closes(close)
    if close.index[-1] < pd.Timestamp(run["end_date"]):
        return "pending"  # 最終日の終値がまだ載っていない
    start, end = _close_on(close, run["base_date"]), _close_on(close, run["end_date"])
    if start is None or end is None or pd.isna(start.get(TOPIX)) or pd.isna(end.get(TOPIX)):
        _set_status(engine, run["run_id"], "error", "基準日か最終日の終値が取れない")
        return "error"
    ret = (end / start - 1).drop(TOPIX).dropna()
    bench = float(end[TOPIX] / start[TOPIX] - 1)
    excess = ret - bench
    stats = cross_section(snaps["score"], excess, snaps["selected"])
    factor_ic = {}
    factors = snaps["factors"].dropna().map(json.loads)
    if len(factors):
        f = pd.DataFrame(list(factors), index=factors.index)
        # n_factors (版 2 の値のあった因子の数) は因子ではないので除く
        factor_ic = {name: rank_ic(f[name], excess) for name in f.columns if name != "n_factors"}
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            insert(screen_outcomes),
            [
                {"run_id": run["run_id"], "ticker": t, "ret": float(ret[t]), "ret_bench": bench, "excess": float(excess[t])}
                for t in ret.index
            ],
        )
        conn.execute(
            insert(screen_stats).values(
                run_id=run["run_id"],
                stage=run["stage"],
                version=run["version"],
                base_date=run["base_date"],
                end_date=run["end_date"],
                detail=json.dumps({"factor_ic": factor_ic}),
                created_at=now,
                **stats,
            )
        )
        conn.execute(update(screen_runs).where(screen_runs.c.run_id == run["run_id"]).values(status="scored"))
    return "scored"


def _set_status(engine: Engine, run_id: int, status: str, note: str) -> None:
    with engine.begin() as conn:
        conn.execute(update(screen_runs).where(screen_runs.c.run_id == run_id).values(status=status, note=note))


def score_due(engine: Engine, today: date, fetch: Fetch = download_bars) -> dict[str, int]:
    """最終日を過ぎた週の回を採点する。"""
    with engine.connect() as conn:
        due = [
            dict(r._mapping)
            for r in conn.execute(
                select(screen_runs)
                .where(screen_runs.c.status == "pending", screen_runs.c.end_date <= today)
                .order_by(screen_runs.c.base_date)
            )
        ]
    counts: dict[str, int] = {}
    for run in due:
        try:
            status = score_run(engine, run, fetch)
        except Exception:
            log.exception("screen scoring failed for run %s", run["run_id"])
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
    return counts


def summary(engine: Engine, version: str | None = None) -> dict[str, Any]:
    """採点した週の回の指標を、重なりを見込んだ信頼区間つきでまとめる。"""
    q = select(screen_stats).order_by(screen_stats.c.base_date)
    if version:
        q = q.where(screen_stats.c.version == version)
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(q)]
    out: dict[str, Any] = {"weeks": len(rows)}
    if not rows:
        return out
    out["period"] = [rows[0]["base_date"].isoformat(), rows[-1]["base_date"].isoformat()]
    for key in ("ic", "top_bottom", "top_decile_excess", "selected_excess"):
        out[key] = hac_mean([r[key] for r in rows], OVERLAP_LAGS)
    ics = [r["ic"] for r in rows if r["ic"] is not None]
    out["ic_positive_share"] = sum(1 for v in ics if v > 0) / len(ics) if ics else None
    return out


def run_daily(engine: Engine, client: httpx.Client | None, today: date, fetch: Fetch = download_bars) -> dict:
    """毎日: 取り込み (トークンがあれば。点数と、版 2 の決算の数字) と採点。"""
    from llm_eval.fundamentals import ingest_fundamentals

    ingested = ingest_screens(engine, client) if client is not None else 0
    filings = 0
    if client is not None:
        try:
            filings = ingest_fundamentals(engine, client)
        except httpx.HTTPStatusError as exc:
            # 決算の数字の API がまだないエージェント (版 1 だけ) でも、点数の採点は続ける
            log.warning("fundamentals ingest skipped: %s", exc)
    return {"ingested": ingested, "fundamentals": filings, **score_due(engine, today, fetch)}
