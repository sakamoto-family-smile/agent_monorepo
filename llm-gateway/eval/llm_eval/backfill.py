"""学習の締め切りより後の期間を、当時の日付で分析させる (PROPOSAL-0020 §4.5.1)。``llm-eval backfill``。

LLM を過去の日付で試せないのは、学習データに結果が含まれる恐れがあるから。モデルの学習の締め切り
(``BACKFILL_MODEL_CUTOFF``) から 1 か月の余裕を取った後の期間なら、その恐れはない。

1. 計画: ``BACKFILL_FROM`` 以降の各週の最後の営業日について、その日までの価格で段 1 の点数を計算し、
   上位 ``top`` と、上位以外からランダムに ``controls`` 銘柄を選ぶ (``backfill_jobs``)。
   21 営業日後がもう来ている週だけを選ぶ (すぐ採点できる)。
2. 締め切りの確認: 月ごとに、分析と同じモデルにその月の騰落率と大きな出来事を尋ね
   (エージェントの ``/internal/cutoff-probe``)、2 銘柄以上の騰落率を言い当てたか、出来事を挙げた月は使わない
   (``backfill_probes``)。確かめていない月は流さない。
3. 分析: 1 回の実行で ``BACKFILL_MAX`` 件まで、エージェントの ``/internal/backfill`` に 1 件ずつ頼む
   (run_kind=backfill)。レポートはふつうの取り込みで入り、ふつうに採点される。
   集計は前向きの分析と分ける (`llm-eval fast-summary`)。

費用がかかるので既定は 0 件。夜間に数日に分けて流す。
"""

from __future__ import annotations

import calendar as std_calendar
import json
import logging
import math
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import numpy as np
import pandas as pd
from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Engine
from stock_factors import (
    MIN_HISTORY,
    clean_closes,
    compute_factors,
    score_factors,
    select_by_trading_value,
    select_top,
)
from stock_factors.universe import VALUE_WINDOW

from llm_eval.calendar import TSE, add_business_days, is_business_day
from llm_eval.fast_db import backfill_jobs, backfill_probes
from llm_eval.prices import TOPIX
from llm_eval.screening import is_week_end

log = logging.getLogger(__name__)

HORIZON = 21
UNIVERSE = 1000
PER_SECTOR = 3
# 対照は上位 10% より下 (中位・下位) から選ぶ
CONTROL_FROM = 0.1
MAX_ATTEMPTS = 3
REQUEST_TIMEOUT = 1200.0  # 1 件の分析は数分かかる

# 締め切りの確認に使う銘柄。どれも売買が多く、月ごとの騰落率が話題になりやすい
PROBE_ITEMS = (
    ("1306.T", "TOPIX 連動型上場投資信託"),
    ("7203.T", "トヨタ自動車"),
    ("8306.T", "三菱UFJフィナンシャル・グループ"),
    ("6758.T", "ソニーグループ"),
    ("9984.T", "ソフトバンクグループ"),
)
# 実際の騰落率からこの幅 (% ポイント) の中なら言い当てたとみなす。これだけの銘柄を言い当てたら、その月を使わない
PROBE_TOLERANCE = 1.5
PROBE_KNOWN_HITS = 2

Bars = Callable[[list[str], date, date], tuple[pd.DataFrame, pd.DataFrame]]


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip() else default


@dataclass(frozen=True)
class BackfillSettings:
    from_date: date | None  # BACKFILL_FROM。空なら流さない
    max_runs: int  # BACKFILL_MAX。1 回の実行で頼む分析の上限
    model_cutoff: date  # BACKFILL_MODEL_CUTOFF。分析に使うモデルの学習の締め切り
    top: int = 20
    controls: int = 10

    @classmethod
    def from_env(cls) -> BackfillSettings:
        raw_from = os.environ.get("BACKFILL_FROM", "").strip()
        return cls(
            from_date=date.fromisoformat(raw_from) if raw_from else None,
            max_runs=_int("BACKFILL_MAX", 0),
            model_cutoff=date.fromisoformat(os.environ.get("BACKFILL_MODEL_CUTOFF", "") or "2026-06-30"),
            top=_int("BACKFILL_TOP", 20),
            controls=_int("BACKFILL_CONTROLS", 10),
        )


def earliest_as_of(cutoff: date) -> date:
    """締め切りの月の翌月を余裕に取り、その次の月の 1 日。この日より前の基準日は使わない
    (締め切り 2026-06 → 2026-08-01)。"""
    months = cutoff.year * 12 + cutoff.month - 1 + 2
    return date(months // 12, months % 12 + 1, 1)


def validate(settings: BackfillSettings) -> None:
    if settings.from_date is None:
        raise ValueError("BACKFILL_FROM が設定されていません")
    earliest = earliest_as_of(settings.model_cutoff)
    if settings.from_date < earliest:
        raise ValueError(
            f"BACKFILL_FROM ({settings.from_date}) は、モデルの締め切り ({settings.model_cutoff}) から"
            f" 1 か月の余裕を取った {earliest} 以降にしてください"
        )


def plan_weeks(from_date: date, today: date, horizon: int = HORIZON) -> list[date]:
    """``from_date`` 以降の週の最後の営業日のうち、``horizon`` 営業日後が今日より前のもの。"""
    out: list[date] = []
    d = from_date
    while add_business_days(d, horizon, TSE) < today:
        if is_business_day(d, TSE) and is_week_end(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def pick(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    sectors: pd.Series,
    as_of: date,
    *,
    top: int,
    controls: int,
    universe: int = UNIVERSE,
) -> list[dict[str, Any]]:
    """基準日までの価格で段 1 の点数を付け、上位 ``top`` と対照 ``controls`` を選ぶ。種は基準日で決まる。"""
    close = clean_closes(close)
    stocks = [c for c in close.columns if c != TOPIX]
    i = int(close.index.searchsorted(pd.Timestamp(as_of), side="right")) - 1
    if i + 1 < MIN_HISTORY:
        return []
    hist_c = close[stocks].iloc[i + 1 - MIN_HISTORY : i + 1]
    hist_v = volume.reindex(columns=stocks).iloc[i + 1 - MIN_HISTORY : i + 1]
    names = list(select_by_trading_value(hist_c.iloc[-VALUE_WINDOW:], hist_v.iloc[-VALUE_WINDOW:], n=universe).index)
    scored = score_factors(compute_factors(hist_c[names].astype(float), hist_v[names].astype(float)), sectors)
    scored = scored.dropna(subset=["score"])
    tops = select_top(scored["score"], sectors, n=top, per_sector=PER_SECTOR)
    cut = max(top, math.ceil(len(scored) * CONTROL_FROM))
    pool = sorted(t for t in scored.index if t not in tops and scored.at[t, "rank"] > cut)
    rng = np.random.default_rng(int(as_of.strftime("%Y%m%d")))
    ctrls = list(rng.choice(pool, size=min(controls, len(pool)), replace=False)) if pool else []
    out = []
    for ticker, control in [*((t, False) for t in tops), *((str(t), True) for t in sorted(ctrls))]:
        out.append(
            {
                "ticker": ticker,
                "control": control,
                "rank": int(scored.at[ticker, "rank"]),
                "score": float(scored.at[ticker, "score"]),
                "sector33": str(sectors.get(ticker, "不明")),
            }
        )
    return out


def plan(
    engine: Engine,
    weeks: list[date],
    bars: Bars,
    sectors: pd.Series,
    names: pd.Series,
    *,
    top: int,
    controls: int,
) -> int:
    """まだ計画していない週の分析する銘柄を選んで保存する。保存した件数を返す。"""
    with engine.connect() as conn:
        planned = set(conn.scalars(select(backfill_jobs.c.as_of).distinct()))
    todo = [w for w in weeks if w not in planned]
    if not todo:
        return 0
    start = min(todo) - timedelta(days=int(MIN_HISTORY * 1.6))
    close, volume = bars(sorted({*sectors.index, TOPIX}), start, max(todo))
    now = datetime.now(UTC)
    rows = []
    for week in todo:
        for p in pick(close, volume, sectors, week, top=top, controls=controls):
            rows.append(
                {**p, "as_of": week, "name": names.get(p["ticker"]), "status": "pending", "attempts": 0,
                 "updated_at": now}
            )
    if rows:
        with engine.begin() as conn:
            conn.execute(insert(backfill_jobs), rows)
    return len(rows)


# ---------------------------------------------------------------------------
# 締め切りの確認
# ---------------------------------------------------------------------------


def _last_business_day(year: int, month: int) -> date:
    d = date(year, month, std_calendar.monthrange(year, month)[1])
    while not is_business_day(d, TSE):
        d -= timedelta(days=1)
    return d


def month_return(closes: pd.Series, month: str) -> float | None:
    """その月の騰落率 (%)。前月の最後の終値から、その月の最後の終値まで。終値が足りなければ None。"""
    year, mon = (int(x) for x in month.split("-"))
    first = date(year, mon, 1)
    last = _last_business_day(year, mon)
    s = closes.dropna()
    if s.empty or s.index.max() < pd.Timestamp(last):
        return None
    before = s[s.index < pd.Timestamp(first)]
    upto = s[s.index <= pd.Timestamp(last)]
    if before.empty or upto.empty:
        return None
    return float(upto.iloc[-1] / before.iloc[-1] - 1) * 100


def probe_months(engine: Engine, client: httpx.Client, months: list[str], bars: Bars) -> dict[str, bool]:
    """月ごとに、モデルがその月を知っているか (True なら使わない) を返す。確かめた結果は保存し、聞き直さない。"""
    with engine.connect() as conn:
        done = {r.month: bool(r.known) for r in conn.execute(select(backfill_probes))}
    todo = [m for m in months if m not in done]
    if todo:
        start = date.fromisoformat(f"{min(todo)}-01") - timedelta(days=20)
        year, mon = (int(x) for x in max(todo).split("-"))
        closes, _ = bars([t for t, _ in PROBE_ITEMS], start, _last_business_day(year, mon))
    for month in todo:
        actual = {t: (month_return(closes[t], month) if t in closes.columns else None) for t, _ in PROBE_ITEMS}
        if all(v is None for v in actual.values()):
            log.warning("backfill probe: no prices for %s; skip", month)
            continue
        resp = client.post(
            "/internal/cutoff-probe",
            json={"month": month, "items": [{"ticker": t, "name": n} for t, n in PROBE_ITEMS]},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json()
        answers = body.get("returns") or {}
        detail = {t: {"answer": answers.get(t), "actual": actual[t]} for t, _ in PROBE_ITEMS}
        answered = [t for t in detail if detail[t]["answer"] is not None]
        hits = [
            t for t in answered
            if detail[t]["actual"] is not None and abs(float(detail[t]["answer"]) - detail[t]["actual"]) <= PROBE_TOLERANCE
        ]
        # モデルは騰落率の数字は控えがちで、出来事のほうを答える (締め切り前の月で確かめた)。
        # 出来事を挙げた月も、念のため使わない (人が backfill_probes の event を見て判断する)
        known = len(hits) >= PROBE_KNOWN_HITS or bool(body.get("event"))
        with engine.begin() as conn:
            conn.execute(
                insert(backfill_probes).values(
                    month=month, known=known, hits=len(hits), answered=len(answered), event=body.get("event"),
                    detail=json.dumps(detail), probed_at=datetime.now(UTC),
                )
            )
        log.info("backfill probe %s: answered %d, hits %d, known=%s", month, len(answered), len(hits), known)
        done[month] = known
    return {m: done[m] for m in months if m in done}


# ---------------------------------------------------------------------------
# 分析
# ---------------------------------------------------------------------------


def run_jobs(engine: Engine, client: httpx.Client, max_runs: int, allowed_months: set[str]) -> dict[str, int]:
    """確かめて使ってよい月の、まだの分析を ``max_runs`` 件まで頼む。"""
    counts = {"ran": 0, "failed": 0}
    if max_runs <= 0:
        return counts
    with engine.connect() as conn:
        pending = [
            dict(r._mapping)
            for r in conn.execute(
                select(backfill_jobs)
                .where(backfill_jobs.c.status == "pending")
                .order_by(backfill_jobs.c.as_of, backfill_jobs.c.control, backfill_jobs.c.rank)
            )
        ]
    jobs = [j for j in pending if j["as_of"].strftime("%Y-%m") in allowed_months][:max_runs]
    for job in jobs:
        key = (backfill_jobs.c.as_of == job["as_of"]) & (backfill_jobs.c.ticker == job["ticker"])
        try:
            resp = client.post(
                "/internal/backfill",
                json={"ticker": job["ticker"], "as_of": job["as_of"].isoformat(), "company_name": job.get("name")},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            report_id = int(resp.json()["report_id"])
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            attempts = (job.get("attempts") or 0) + 1
            status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
            with engine.begin() as conn:
                conn.execute(
                    update(backfill_jobs).where(key).values(
                        status=status, attempts=attempts, note=f"{type(exc).__name__}: {exc}"[:200],
                        updated_at=datetime.now(UTC),
                    )
                )
            log.warning("backfill %s %s failed (%d/%d): %s", job["ticker"], job["as_of"], attempts, MAX_ATTEMPTS, exc)
            counts["failed"] += 1
            continue
        with engine.begin() as conn:
            conn.execute(
                update(backfill_jobs).where(key).values(
                    status="done", report_id=report_id, attempts=(job.get("attempts") or 0) + 1, note=None,
                    updated_at=datetime.now(UTC),
                )
            )
        counts["ran"] += 1
    return counts


def status(engine: Engine) -> dict[str, int]:
    with engine.connect() as conn:
        rows = conn.execute(select(backfill_jobs.c.status, func.count()).group_by(backfill_jobs.c.status)).all()
    return {s: int(n) for s, n in rows}


def run_backfill(
    engine: Engine,
    client: httpx.Client,
    settings: BackfillSettings,
    today: date,
    bars: Bars,
    sectors: pd.Series,
    names: pd.Series,
) -> dict[str, Any]:
    """計画 → 締め切りの確認 → 分析 (``max_runs`` 件まで) を流し、進み具合を返す。"""
    validate(settings)
    weeks = plan_weeks(settings.from_date, today)
    planned = plan(engine, weeks, bars, sectors, names, top=settings.top, controls=settings.controls)
    months = sorted({w.strftime("%Y-%m") for w in weeks})
    probes = probe_months(engine, client, months, bars)
    known = sorted(m for m, k in probes.items() if k)
    allowed = {m for m, k in probes.items() if not k}
    counts = run_jobs(engine, client, settings.max_runs, allowed)
    return {
        "weeks": [w.isoformat() for w in weeks],
        "planned": planned,
        "known_months": known,
        "unprobed_months": sorted(set(months) - set(probes)),
        **counts,
        "status": status(engine),
    }
