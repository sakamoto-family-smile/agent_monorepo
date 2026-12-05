import json
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from conftest import business_days
from sqlalchemy import func, insert, select

from llm_eval.calendar import add_business_days
from llm_eval.db import report_snapshots
from llm_eval.prices import TOPIX
from llm_eval.sim import run as sim_run
from llm_eval.sim.config import SimSettings
from llm_eval.sim.db import bars, sim_nav, sim_stats, sim_strategies, sim_trades
from llm_eval.sim.strategies import StrategyVersionError, load_definitions

DAYS = business_days(date(2025, 10, 1), date(2027, 1, 29))
TICKERS = ["A.T", "B.T", "C.T", "D.T"]


def _frames(seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.DatetimeIndex(DAYS)
    close = {}
    for i, t in enumerate([TOPIX, *TICKERS]):
        close[t] = 1000 * (1 + i) * np.cumprod(1 + rng.normal(0.0003, 0.012, len(idx)))
    close = pd.DataFrame(close, index=idx)
    opened = close.shift(1).fillna(close) * (1 + rng.normal(0, 0.003, close.shape))
    return opened, close


def fake_fetch(calls=None, seed=0):
    def fetch(tickers, start, end, fields=("Close", "Volume")):
        if calls is not None:
            calls.append((tuple(tickers), start, end, tuple(fields)))
        opened, close = _frames(seed)
        cols = [t for t in tickers if t in close.columns]
        return opened[cols], close[cols]

    return fetch


def _add(engine, rid, ticker, stance, created, run_kind="panel", confidence="high"):
    base = date.fromisoformat(created[:10])
    with engine.begin() as conn:
        conn.execute(
            insert(report_snapshots).values(
                report_id=rid,
                ticker=ticker,
                created_at=created,
                run_kind=run_kind,
                stance=stance,
                confidence=confidence,
                base_date=base,
                end_date=add_business_days(base, 21),
                ingested_at=datetime.now(UTC),
                score_status="pending",
                score_attempts=0,
            )
        )


def _seed(engine):
    rid = 1
    for week in range(10):
        day = date(2026, 9, 7) + timedelta(weeks=week)
        created = f"{day.isoformat()} 00:00:00"  # 09:00 JST 前 → その日の寄り付き
        for t, stance in zip(TICKERS, ["bullish", "bearish", "neutral", "bullish"], strict=True):
            _add(engine, rid, t, stance, created)
            rid += 1
    _add(engine, rid, "A.T", "bullish", "2026-10-01 05:00:00", run_kind="user")
    _add(engine, rid + 1, "B.T", "bearish", "2026-10-02 05:00:00", run_kind="user", confidence="low")
    _add(engine, rid + 2, "A.T", "bullish", "2026-10-02 05:00:00", run_kind="replay")
    _add(engine, rid + 3, "AAPL", "bullish", "2026-10-02 05:00:00", run_kind="user")


SETTINGS = SimSettings(enabled=True, capital=1_000_000, user_notional=100_000, random_n=100)


def test_registers_strategies_and_counts_only_later_analyses(engine):
    _seed(engine)
    # 登録はいまなので、過去の分析は数えない
    out = sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch())
    assert out["signals"] == 42 and out["stored"]
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sim_strategies)).scalar() == 7
        assert conn.execute(select(func.count()).select_from(sim_trades)).scalar() == 0
        stats = conn.execute(select(sim_stats)).all()
    assert {(s.strategy, s.scope) for s in stats} == {
        ("long_only", "panel"), ("long_only", "user"), ("long_short", "panel"), ("long_short", "user"),
        ("equal", "panel"), ("topix", "panel"), ("topix", "user"),
        ("funnel_s1", "screen_s1"), ("funnel_s2", "screen_s2"), ("funnel_s3", "funnel"),
    }
    assert all(s.n == 0 for s in stats)


def test_full_run_stores_trades_nav_and_stats_idempotently(engine):
    _seed(engine)
    from llm_eval.sim.strategies import register

    register(engine, load_definitions(), now=datetime(2026, 1, 1, tzinfo=UTC))
    calls = []
    out = sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch(calls))
    assert calls[0][3] == ("Open", "Close") and TOPIX in calls[0][0] and "AAPL" not in calls[0][0]
    lo = out["results"]["long_only.v1:panel"]
    assert lo["n"] == 40 and lo["open"] == 0 and lo["p_random"] is not None
    assert out["results"]["long_only.v1:user"]["n"] == 2
    with engine.connect() as conn:
        n_trades = conn.execute(select(func.count()).select_from(sim_trades)).scalar()
        n_nav = conn.execute(select(func.count()).select_from(sim_nav)).scalar()
        n_bars = conn.execute(select(func.count()).select_from(bars)).scalar()
        detail = json.loads(
            conn.execute(
                select(sim_stats.c.detail).where(
                    sim_stats.c.strategy == "long_short", sim_stats.c.scope == "panel"
                )
            ).scalar()
        )
        topix_nav = conn.execute(
            select(sim_nav.c.nav).where(sim_nav.c.strategy == "topix").order_by(sim_nav.c.date.desc())
        ).first()
    assert n_trades > 0 and n_nav > 0 and n_bars == 5 * len(DAYS)
    assert detail["ic_n"] == 10 and "excess_annual_ci95" in detail and detail["random"]["n"] == 100
    assert topix_nav.nav == pytest.approx(1_000_000 + out["results"]["topix.v1:panel"]["pnl"])
    # もう一度流しても行は増えない
    sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch())
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sim_trades)).scalar() == n_trades
        assert conn.execute(select(func.count()).select_from(sim_nav)).scalar() == n_nav


def test_since_returns_reference_without_storing(engine):
    _seed(engine)
    out = sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch(), since=date(2026, 9, 1))
    assert not out["stored"] and out["results"]["equal.v1:panel"]["n"] == 40
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(sim_trades)).scalar() == 0


def test_changed_definition_without_version_bump_stops(engine):
    defs = load_definitions()
    sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch(), definitions=defs)
    changed = [dict(d, weights={"high": 0.9}) if d["name"] == "long_only" else d for d in defs]
    with pytest.raises(StrategyVersionError):
        sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch(), definitions=changed)
    # 説明文だけの変更は版を上げなくてよい
    reworded = [dict(d, description="x") for d in defs]
    sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch(), definitions=reworded)


def test_settings_from_env(monkeypatch):
    assert SimSettings.from_env().enabled is False
    monkeypatch.setenv("EVAL_SIM_ENABLED", "true")
    monkeypatch.setenv("EVAL_SIM_LOT", "100")
    s = SimSettings.from_env()
    assert s.enabled and s.lot == 100 and s.capital == 1_000_000 and s.cost_bps == 10


# ---------------------------------------------------------------------------
# 多段の絞り込みの戦略 (PROPOSAL-0020 PR5)
# ---------------------------------------------------------------------------


def _seed_screens(engine, weeks=4):
    """毎週金曜の段 1 (40 銘柄、上位 30 に印)・段 2 (上位 3 に印)・段 3 (上位 3 + 対照 1) と、段 3 のレポート。"""
    from llm_eval.screen_db import screen_run_info, screen_runs, screen_snapshots

    rid, report = 1, 1000
    with engine.begin() as conn:
        for week in range(weeks):
            base = date(2026, 9, 4) + timedelta(weeks=week)
            for stage in (1, 2, 3):
                conn.execute(
                    insert(screen_runs).values(
                        run_id=rid, stage=stage, version=f"s{stage}-v1", base_date=base,
                        end_date=add_business_days(base, 21), week_end=True, status="scored",
                        ingested_at=datetime.now(UTC),
                    )
                )
                created = f"{base.isoformat()} 11:05:00" if stage == 1 else f"{(base + timedelta(days=1)).isoformat()} 01:00:00"
                conn.execute(insert(screen_run_info).values(run_id=rid, created_at=created))
                n = {1: 40, 2: 6, 3: 4}[stage]
                rows = []
                for i in range(n):
                    rows.append(
                        {"run_id": rid, "ticker": TICKERS[i] if i < 4 else f"X{i}",
                         "score": float(n - i), "rank": i + 1,
                         "selected": (i < 30) if stage == 1 else (i < 3), "control": stage == 3 and i == 3}
                    )
                conn.execute(insert(screen_snapshots), rows)
                rid += 1
    for week in range(weeks):
        day = date(2026, 9, 5) + timedelta(weeks=week)  # 土曜の朝 (JST) に段 3 のレポート
        for i, (t, stance) in enumerate(zip(TICKERS, ["bullish", "neutral", "bearish", "bullish"], strict=True)):
            kind = "funnel_control" if i == 3 else "funnel"
            _add(engine, report, t, stance, f"{day.isoformat()} 02:00:00", run_kind=kind)
            report += 1


def test_funnel_strategies_buy_each_stage_top(engine):
    from llm_eval.sim.strategies import register

    _seed_screens(engine)
    register(engine, load_definitions(), now=datetime(2026, 1, 1, tzinfo=UTC))
    out = sim_run.run(engine, SETTINGS, date(2027, 1, 29), fetch=fake_fetch())
    res = out["results"]
    # 段 1 の上位 20 のうち日本株の 4 銘柄 (残りは架空のコードで数えない)、段 2 の上位 3、段 3 は対照を除く 3 件
    assert res["funnel_s1.v1:screen_s1"]["n"] == 4 * 4
    assert res["funnel_s2.v1:screen_s2"]["n"] == 3 * 4
    assert res["funnel_s3.v1:funnel"]["n"] == 3 * 4 and res["funnel_s3.v1:funnel"]["p_random"] is not None
    with engine.connect() as conn:
        trades = conn.execute(select(sim_trades).where(sim_trades.c.strategy == "funnel_s2")).all()
        s3 = conn.execute(select(sim_trades).where(sim_trades.c.strategy == "funnel_s3", sim_trades.c.role == "signal")).all()
    # 金曜の引け後・土曜の朝に作られた回は、翌週の最初の営業日 (祝日なら次の日) の寄り付きで買う
    firsts = {min(d for d in DAYS if d > date(2026, 9, 5) + timedelta(weeks=w)) for w in range(4)}
    assert {t.entry_date for t in trades} == firsts
    assert all(t.report_id < 0 for t in trades)
    # 段 3 は強気 (A.T) だけを買う。対照 (D.T) は売買しない
    assert {t.ticker for t in s3} == {"A.T"}
    assert out["results"]["long_only.v1:panel"]["n"] == 0  # 段 3 のレポートはパネルの戦略に混ぜない
