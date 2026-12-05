"""仮想売買を最初から計算し直して保存する (PROPOSAL-0019 §4.1)。

    report_snapshots (パネル・利用者・段 3 の分析) と、多段の絞り込みの段 1・2 の上位 (PROPOSAL-0020 PR5)
      → 始値・終値の取り直し → 約定 → 戦略ごとの持ち高 → sim_trades / sim_nav / sim_stats を置き換える

途中の状態は持たないので、価格の訂正や戦略の追加にも同じ手順で対応できる。
戦略は登録した日時より後の分析だけを数える (``since`` を渡すと、その日からの参考の計算を保存せずに返す)。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import delete, insert, select
from sqlalchemy.engine import Engine

from llm_eval.checks import parse_created_at
from llm_eval.db import report_snapshots
from llm_eval.prices import TOPIX
from llm_eval.screen_db import screen_run_info, screen_runs, screen_snapshots
from llm_eval.sim import bars as bars_mod
from llm_eval.sim import metrics
from llm_eval.sim.config import SimSettings
from llm_eval.sim.db import ensure_tables, sim_nav, sim_stats, sim_trades
from llm_eval.sim.engine import (
    COHORT_SCOPES,
    JST,
    Bars,
    Costs,
    Execution,
    Leg,
    Signal,
    Strategy,
    build_legs,
    execute,
    nav_series,
    slots_for,
)
from llm_eval.sim.strategies import SCOPES as STRATEGY_SCOPES
from llm_eval.sim.strategies import load_definitions, register, to_strategy

log = logging.getLogger(__name__)

# 売買に数えるレポートの種類。段 3 の対照 (funnel_control)・再実行・過去の日付の分析は数えない
SCOPES = ("panel", "user", "funnel")
# 多段の絞り込みの段ごとの範囲と、段 1 で買う上位の数 (PROPOSAL-0020 §4.4)
SCREEN_SCOPES = {1: "screen_s1", 2: "screen_s2"}
STAGE1_TOP = 20
# PR5 より前に取り込んだ回は作られた時刻がないので、基準日の段 1 の計算の時刻 (20:00 JST) とみなす
SCREEN_DEFAULT_TIME = time(20, 0)
# β を出すのに約 1 年分の日足が要る
HISTORY_DAYS = 400
MIN_ANNUALIZE_DAYS = 20
TOPIX_BASELINE = Strategy(name="topix", version=0, kind="topix", scopes=STRATEGY_SCOPES)


def load_signals(engine: Engine) -> list[Signal]:
    """判断のあるパネル・利用者・段 3 の日本株の分析と、段 1・2 の上位。再実行 (replay) と米国株は数えない。"""
    with engine.connect() as conn:
        rows = conn.execute(
            select(report_snapshots).where(
                report_snapshots.c.run_kind.in_(SCOPES), report_snapshots.c.stance.is_not(None)
            )
        ).all()
    out = []
    for r in rows:
        created = parse_created_at(r.created_at)
        if created is None or not r.ticker.upper().endswith(".T"):
            continue
        out.append(
            Signal(
                report_id=r.report_id,
                ticker=r.ticker,
                created_at=created,
                stance=r.stance,
                confidence=r.confidence,
                scope=r.run_kind,
                base_date=r.base_date,
                end_date=r.end_date,
            )
        )
    out += load_screen_signals(engine)
    return sorted(out, key=lambda s: (s.created_at, s.report_id))


def load_screen_signals(engine: Engine) -> list[Signal]:
    """週の最後の営業日の段 1 の上位 20 と、段 2 の上位 (印の付いた銘柄) を、買う判断として並べる。

    ID はレポートと重ならないよう負の数 (−(回 × 1000 + 順番))。作られた時刻より後の最初の寄り付きで買う。
    """
    with engine.connect() as conn:
        runs = conn.execute(
            select(screen_runs, screen_run_info.c.created_at)
            .join(screen_run_info, screen_run_info.c.run_id == screen_runs.c.run_id, isouter=True)
            .where(
                screen_runs.c.stage.in_(tuple(SCREEN_SCOPES)),
                screen_runs.c.week_end.is_(True),
                screen_runs.c.status.in_(("pending", "scored")),
            )
        ).all()
        if not runs:
            return []
        snaps = conn.execute(
            select(screen_snapshots).where(screen_snapshots.c.run_id.in_([r.run_id for r in runs]))
        ).all()
    by_run: dict[int, list] = {}
    for row in snaps:
        by_run.setdefault(row.run_id, []).append(row)
    out = []
    for run in runs:
        rows = by_run.get(run.run_id, [])
        if run.stage == 1:
            picks = sorted((r for r in rows if r.rank is not None), key=lambda r: r.rank)[:STAGE1_TOP]
        else:
            picks = sorted((r for r in rows if r.selected and not r.control), key=lambda r: (r.rank or 10**6))
        created = parse_created_at(run.created_at) or datetime.combine(run.base_date, SCREEN_DEFAULT_TIME, tzinfo=JST)
        for i, r in enumerate(picks):
            if not r.ticker.upper().endswith(".T"):
                continue
            out.append(
                Signal(
                    report_id=-(run.run_id * 1000 + i + 1),
                    ticker=r.ticker,
                    created_at=created,
                    stance="bullish",
                    confidence=None,
                    scope=SCREEN_SCOPES[run.stage],
                    base_date=run.base_date,
                )
            )
    return out


def _annualize(ret: float, days: int) -> float | None:
    if days < MIN_ANNUALIZE_DAYS or ret <= -1:
        return None
    return float((1 + ret) ** (metrics.TRADING_DAYS / days) - 1)


def evaluate(
    strategy: Strategy,
    scope: str,
    executions: Sequence[Execution],
    bars: Bars,
    as_of: date,
    settings: SimSettings,
) -> tuple[list[Leg], pd.DataFrame, dict]:
    """1 つの戦略・範囲の持ち高・評価額・指標。TOPIX 比は同じ分析で `topix` を計算して比べる。"""
    costs = Costs(cost_bps=settings.cost_bps, short_fee=settings.short_fee, lot=settings.lot)
    args = (scope, as_of, costs, settings.capital, settings.user_notional)
    legs = build_legs(strategy, executions, *args)
    base_legs = build_legs(TOPIX_BASELINE, executions, *args)
    pnl = float(sum(leg.pnl for leg in legs))
    base_pnl = float(sum(leg.pnl for leg in base_legs))
    stats: dict = {
        "n": len(executions),
        "as_of": as_of.isoformat(),
        "pnl": pnl,
        "topix_pnl": base_pnl,
        **metrics.trade_stats(legs),
    }
    nav = pd.DataFrame()
    if scope in COHORT_SCOPES:
        capital = settings.capital
        nav = nav_series(legs, bars, capital, as_of)
        base_nav = nav_series(base_legs, bars, capital, as_of)
        excess_daily = metrics.daily_excess(nav["nav"], base_nav["nav"], capital) if not nav.empty else pd.Series()
        stats.update(
            capital=capital,
            days=len(nav),
            ret=pnl / capital,
            annualized=_annualize(pnl / capital, len(nav)),
            excess=(pnl - base_pnl) / capital,
            max_drawdown=metrics.max_drawdown(nav["nav"]) if not nav.empty else None,
            information_ratio=metrics.information_ratio(excess_daily),
            excess_annual_ci95=metrics.block_bootstrap_ci(excess_daily.to_numpy()),
        )
    else:
        invested = settings.user_notional * len(executions)
        per_trade = _per_report_excess(legs, base_legs, settings.user_notional)
        stats.update(
            capital=invested,
            ret=pnl / invested if invested else None,
            excess=(pnl - base_pnl) / invested if invested else None,
            excess_per_trade_mean=float(np.mean(per_trade)) if per_trade else None,
        )
    stats.update(_signal_tests(strategy, scope, executions, settings))
    return legs, nav, stats


def _per_report_excess(legs: Sequence[Leg], base_legs: Sequence[Leg], notional: float) -> list[float]:
    pnl: dict[int, float] = {}
    for leg in legs:
        pnl[leg.report_id] = pnl.get(leg.report_id, 0.0) + leg.pnl
    base: dict[int, float] = {}
    for leg in base_legs:
        base[leg.report_id] = base.get(leg.report_id, 0.0) + leg.pnl
    return [(pnl.get(r, 0.0) - b) / notional for r, b in base.items()]


def _signal_tests(
    strategy: Strategy, scope: str, executions: Sequence[Execution], settings: SimSettings
) -> dict:
    """判断に従う戦略だけ: 組ごとの IC と、でたらめな判断との比較。"""
    if strategy.kind not in ("long_only", "long_short") or not executions:
        return {}
    hedged = strategy.kind == "long_short"
    slots = slots_for(executions, scope, settings.capital, settings.user_notional)
    groups = metrics.cohorts(executions, strategy, slots, hedged)
    if scope not in COHORT_SCOPES:
        # 利用者の分析は時刻がまちまちなので、全体を 1 つの組とみなして入れ替える
        groups = [
            metrics.Cohort(
                weights=np.concatenate([g.weights for g in groups]),
                excess=np.concatenate([g.excess for g in groups]),
                slot=settings.user_notional,
            )
        ]
    ics = metrics.ic_by_cohort(groups)
    return {
        "ic_mean": float(np.mean(ics)) if ics else None,
        "ic_n": len(ics),
        "random": metrics.random_pvalue(groups, long_only=not hedged, n=settings.random_n),
    }


def _store(
    engine: Engine, strategy: Strategy, scope: str, legs: Sequence[Leg], nav: pd.DataFrame, stats: dict
) -> None:
    key = (strategy.name, strategy.version, scope)
    as_of = date.fromisoformat(stats["as_of"])
    now = datetime.now(UTC)
    random = stats.get("random") or {}
    with engine.begin() as conn:
        for table in (sim_trades, sim_nav):
            conn.execute(
                delete(table).where(
                    table.c.strategy == key[0], table.c.version == key[1], table.c.scope == key[2]
                )
            )
        conn.execute(
            delete(sim_stats).where(
                sim_stats.c.strategy == key[0],
                sim_stats.c.version == key[1],
                sim_stats.c.scope == key[2],
                sim_stats.c.window_end == as_of,
            )
        )
        if legs:
            conn.execute(
                insert(sim_trades),
                [
                    {
                        "strategy": key[0],
                        "version": key[1],
                        "scope": scope,
                        "report_id": leg.report_id,
                        "cohort": leg.cohort,
                        "ticker": leg.ticker,
                        "role": leg.role,
                        "side": leg.side,
                        "shares": leg.shares,
                        "entry_date": leg.entry_date,
                        "entry_price": leg.entry_price,
                        "exit_date": leg.exit_date,
                        "exit_price": leg.exit_price,
                        "exit_reason": "maturity" if leg.closed else "open",
                        "cost": leg.cost,
                        "fee": leg.fee,
                        "gap": leg.gap,
                        "pnl": leg.pnl,
                    }
                    for leg in legs
                ],
            )
        if not nav.empty:
            conn.execute(
                insert(sim_nav),
                [
                    {
                        "strategy": key[0],
                        "version": key[1],
                        "scope": scope,
                        "date": d,
                        "nav": float(r.nav),
                        "gross": float(r.gross),
                        "positions": int(r.positions),
                    }
                    for d, r in nav.iterrows()
                ],
            )
        conn.execute(
            insert(sim_stats).values(
                strategy=key[0],
                version=key[1],
                scope=scope,
                window_end=as_of,
                n=stats["n"],
                pnl=stats.get("pnl"),
                ret=stats.get("ret"),
                excess=stats.get("excess"),
                p_random=random.get("p_value"),
                detail=json.dumps(stats, ensure_ascii=False, default=str),
                created_at=now,
            )
        )


def run(
    engine: Engine,
    settings: SimSettings,
    today: date | None = None,
    *,
    fetch: bars_mod.Fetch | None = None,
    since: date | None = None,
    definitions: list[dict] | None = None,
) -> dict:
    """全戦略を計算し直す。``since`` を渡したら、その日からの参考の計算を保存せずに返す。"""
    ensure_tables(engine)
    today = today or datetime.now(JST).date()
    defs = definitions if definitions is not None else load_definitions()
    registered = register(engine, defs)
    signals = load_signals(engine)
    out: dict = {"signals": len(signals), "stored": since is None, "results": {}}
    if not signals:
        return out
    tickers = sorted({s.ticker for s in signals} | {TOPIX})
    start = min(s.created_at.astimezone(JST).date() for s in signals) - timedelta(days=HISTORY_DAYS)
    bars = bars_mod.refresh(engine, tickers, start, today, fetch)
    topix = bars.get(TOPIX)
    if topix is None or topix["close"].dropna().empty:
        out["error"] = "no_topix"
        return out
    as_of = min(today, max(d for d in topix["close"].dropna().index))
    executions, skipped = execute(signals, bars, as_of)
    out["as_of"] = as_of.isoformat()
    out["skipped"] = _count(skipped.values())
    for d in defs:
        strategy = to_strategy(d)
        cutoff = (
            datetime.combine(since, datetime.min.time(), tzinfo=JST)
            if since
            else registered[(strategy.name, strategy.version)]
        )
        for scope in strategy.scopes:
            chosen = [e for e in executions if e.signal.scope == scope and e.signal.created_at >= cutoff]
            legs, nav, stats = evaluate(strategy, scope, chosen, bars, as_of, settings)
            if since is None:
                _store(engine, strategy, scope, legs, nav, stats)
            out["results"][f"{strategy.name}.v{strategy.version}:{scope}"] = _brief(stats)
    return out


def _count(values) -> dict[str, int]:
    counts: dict[str, int] = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    return counts


def _brief(stats: dict) -> dict:
    keys = (
        "n", "pnl", "ret", "excess", "annualized", "max_drawdown", "information_ratio",
        "excess_annual_ci95", "win_rate", "ic_mean", "ic_n", "cost", "gap", "open",
    )
    out = {k: stats.get(k) for k in keys if k in stats}
    if stats.get("random"):
        out["p_random"] = stats["random"]["p_value"]
    return out
