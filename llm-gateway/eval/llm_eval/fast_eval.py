"""詳細レポートの評価を早める (PROPOSAL-0020 §4.5) 採点とまとめ。

- A1: 5 営業日の判断を、21 営業日の判断と同じ決まり (TOPIX 比・中立の幅 ±k·σ·√5) で採点する → ``outcomes_short``
- B1: 21 営業日の超過リターンから、その基準日の約 1000 銘柄の横断面で業種と段 1 の因子で説明できる分を
  回帰で除き、残り (個別部分) で採点する → ``outcomes_resid``。段 1 の版 2 (PR3) の回が基準日の直前に
  あれば、その割安さ (PER・PBR の逆数) と規模 (時価総額の対数) も回帰に入れる
- B2: 同じ週に分析した銘柄の中で、判断のスコアと超過リターンの順位相関、強気と弱気の差を取る (まとめで計算する)

まとめは、前向きの分析 (利用者・パネルなど) と、過去の日付の分析 (run_kind=backfill) を分けて出す。
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sqlalchemy import and_, insert, select, update
from sqlalchemy.engine import Engine
from stock_factors import (
    FACTOR_NAMES,
    MIN_HISTORY,
    clean_closes,
    compute_factors,
    select_by_trading_value,
)
from stock_factors.factors import MIN_FACTORS
from stock_factors.universe import VALUE_WINDOW

from llm_eval import disturbance, metrics, scoring
from llm_eval.calendar import TSE, add_business_days, market_for_ticker
from llm_eval.db import outcomes, report_snapshots
from llm_eval.fast_db import outcomes_resid, outcomes_short, report_extras
from llm_eval.prices import MarketData
from llm_eval.screen_db import screen_runs, screen_snapshots
from llm_eval.screen_metrics import hac_mean

log = logging.getLogger(__name__)

SHORT_HORIZON = 5
UNIVERSE = 1000
# 横断面の回帰に要る銘柄数
MIN_UNIVERSE = 50
# B2: 1 週に要る銘柄数
MIN_WEEK_NAMES = 5
# 21 営業日先を毎週比べると約 4 回分重なる。5 営業日先はほぼ重ならない
LAGS_21D, LAGS_5D = 4, 1
CONFIDENCE_WEIGHT = {"high": 1.0, "medium": 2 / 3, "low": 1 / 3}
STANCE_SIGN = {metrics.BULLISH: 1.0, metrics.NEUTRAL: 0.0, metrics.BEARISH: -1.0}
BACKFILL = "backfill"

Bars = Callable[[list[str], date, date], tuple[pd.DataFrame, pd.DataFrame]]
# B1 で回帰に足す、段 1 の版 2 の値 (割安さと規模)。基準日からこれ以内の回の値を使う
RESID_EXTRA = ("earnings_yield", "book_yield", "log_mcap")
EXTRA_MAX_AGE = timedelta(days=7)
# 足す値は、回帰に使う銘柄のこれ以上に値があるときだけ使う
EXTRA_MIN_COVERAGE = 0.5


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def resid_enabled() -> bool:
    """EVAL_RESID_ENABLED: 個別部分 (B1) を毎日の採点で計算する。約 3,700 銘柄の日足を使うので既定は止める。"""
    return os.environ.get("EVAL_RESID_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def cohort(run_kind: str | None) -> str:
    return "backfill" if run_kind == BACKFILL else "forward"


# ---------------------------------------------------------------------------
# 取り込み
# ---------------------------------------------------------------------------


def extras_row(report: dict[str, Any]) -> dict[str, Any] | None:
    """内部 API の 1 件から ``report_extras`` の行を作る。5 営業日の判断も基準日もなければ None。"""
    stance_5d = report.get("stance_5d")
    as_of = _parse_date(report.get("as_of"))
    if not stance_5d and as_of is None:
        return None
    base = _parse_date(report.get("base_date"))
    end_5d = add_business_days(base, SHORT_HORIZON, market_for_ticker(report["ticker"])) if base else None
    scorable = bool(stance_5d) and base is not None and bool(report.get("base_close"))
    return {
        "report_id": report["id"],
        "as_of": as_of,
        "stance_5d": stance_5d,
        "confidence_5d": report.get("confidence_5d"),
        "end_date_5d": end_5d,
        "short_status": "pending" if scorable else "none",
    }


# ---------------------------------------------------------------------------
# A1. 5 営業日の採点
# ---------------------------------------------------------------------------


def score_short(snap: dict[str, Any], data: MarketData, k: float) -> dict[str, Any]:
    """1 件の 5 営業日の判断を採点する。``snap`` は report_snapshots と report_extras を合わせた行。"""
    ticker = snap["ticker"]
    base, end = snap["base_date"], snap["end_date_5d"]
    bench_ticker = scoring.benchmark_for(ticker)
    hist_start = base - timedelta(days=365 * scoring.HISTORY_YEARS + 30)
    stock = data.closes(ticker, hist_start, end)
    bench = data.closes(bench_ticker, hist_start, end)
    if stock.empty or bench.empty:
        raise scoring.NotReady(f"no prices for {ticker} or {bench_ticker}")
    ret_abs = scoring._period_return(stock, base, end)
    ret_bench = scoring._period_return(bench, base, end)
    daily = scoring._aligned_daily(stock, bench, base, scoring.HISTORY_DAYS)
    if len(daily) < scoring.MIN_HISTORY:
        raise scoring.Unscorable(f"only {len(daily)} days of history before {base}")
    band = metrics.neutral_band(k, float((daily["s"] - daily["b"]).std()), SHORT_HORIZON)
    excess = ret_abs - ret_bench
    actual = metrics.classify(excess, band)
    hist = pd.concat({"s": stock, "b": bench}, axis=1).dropna()
    hist = hist[hist.index <= base]
    hist_excess = list(
        disturbance.rolling_returns(hist["s"], SHORT_HORIZON) - disturbance.rolling_returns(hist["b"], SHORT_HORIZON)
    )
    stance = snap.get("stance_5d")
    known = stance in metrics.STANCES
    return {
        "report_id": snap["report_id"],
        "scored_at": datetime.now(UTC),
        "benchmark": bench_ticker,
        "ret_abs": ret_abs,
        "ret_bench": ret_bench,
        "excess": excess,
        "k": k,
        "band_rel": band,
        "actual_rel": actual,
        "hit_rel": (stance == actual) if known else None,
        "brier_model": metrics.brier(metrics.stance_probs(stance, snap.get("confidence_5d")), actual) if known else None,
        "brier_base": metrics.brier(metrics.class_frequencies(hist_excess, band), actual) if known else None,
    }


def score_short_due(engine: Engine, data: MarketData, k: float, now: datetime | None = None) -> dict[str, int]:
    """5 営業日後の終値が確定した判断を採点する。件数を状態ごとに返す。"""
    now = now or datetime.now(UTC)
    with engine.connect() as conn:
        pending = [
            dict(r._mapping)
            for r in conn.execute(
                select(report_snapshots, report_extras.c.stance_5d, report_extras.c.confidence_5d,
                       report_extras.c.end_date_5d)
                .join(report_extras, report_extras.c.report_id == report_snapshots.c.report_id)
                .where(report_extras.c.short_status == "pending")
            )
        ]
    counts = {"scored": 0, "not_due": 0, "not_ready": 0, "unscorable": 0, "error": 0}
    for snap in pending:
        if not scoring.is_due(snap["end_date_5d"], market_for_ticker(snap["ticker"]), now):
            counts["not_due"] += 1
            continue
        try:
            row = score_short(snap, data, k)
        except scoring.NotReady:
            counts["not_ready"] += 1
            continue
        except scoring.Unscorable:
            _set_short_status(engine, snap["report_id"], "unscorable")
            counts["unscorable"] += 1
            continue
        except Exception:
            log.exception("short scoring failed for report %s", snap["report_id"])
            counts["error"] += 1
            continue
        with engine.begin() as conn:
            conn.execute(insert(outcomes_short).values(**row))
            conn.execute(
                update(report_extras).where(report_extras.c.report_id == snap["report_id"]).values(short_status="scored")
            )
        counts["scored"] += 1
    return counts


def _set_short_status(engine: Engine, report_id: int, status: str) -> None:
    with engine.begin() as conn:
        conn.execute(update(report_extras).where(report_extras.c.report_id == report_id).values(short_status=status))


# ---------------------------------------------------------------------------
# B1. 個別部分
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Residuals:
    values: dict[str, tuple[float, float, float]]  # 銘柄 → (超過リターン, 説明できる分, 残り)
    r2: float | None
    n_universe: int


def _zscore(s: pd.Series) -> pd.Series:
    sd = s.std()
    if not sd or math.isnan(sd):
        return s * 0.0
    return ((s - s.mean()) / sd).fillna(0.0)


def residualize(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    sectors: pd.Series,
    base: date,
    end: date,
    tickers: Sequence[str],
    *,
    bench: str = scoring.TOPIX,
    universe: int = UNIVERSE,
    extra: pd.DataFrame | None = None,
) -> Residuals:
    """基準日の平均売買代金の上位 ``universe`` 銘柄 (と ``tickers``) の横断面で、21 営業日の超過リターンを
    業種 (それぞれの定数項) と段 1 の因子 (標準化) に回帰し、``tickers`` の説明できる分と残りを返す。

    因子は基準日までの価格だけで計算する (エージェントの段 1 と同じ stock-factors)。
    """
    close = clean_closes(close)
    filled = close.ffill(limit=5)
    i = int(close.index.searchsorted(pd.Timestamp(base), side="right")) - 1
    j = int(close.index.searchsorted(pd.Timestamp(end), side="right")) - 1
    if i + 1 < MIN_HISTORY or j <= i or bench not in close.columns:
        return Residuals({}, None, 0)
    stocks = [c for c in close.columns if c != bench]
    hist_c = close[stocks].iloc[i + 1 - MIN_HISTORY : i + 1]
    hist_v = volume.reindex(columns=stocks).iloc[i + 1 - MIN_HISTORY : i + 1]
    picked = select_by_trading_value(hist_c.iloc[-VALUE_WINDOW:], hist_v.iloc[-VALUE_WINDOW:], n=universe)
    names = list(dict.fromkeys([*picked.index, *(t for t in tickers if t in stocks)]))
    factors = compute_factors(hist_c[names].astype(float), hist_v[names].astype(float))
    start_px, end_px = filled.iloc[i], filled.iloc[j]
    excess = (end_px[names] / start_px[names] - 1) - float(end_px[bench] / start_px[bench] - 1)
    ok = excess.notna() & (factors.notna().sum(axis=1) >= MIN_FACTORS)
    rows = excess.index[ok]
    if len(rows) < MIN_UNIVERSE:
        return Residuals({}, None, len(rows))
    z = pd.DataFrame({name: _zscore(factors.loc[rows, name]) for name in FACTOR_NAMES})
    if extra is not None:
        for name in RESID_EXTRA:
            if name in extra.columns:
                col = pd.to_numeric(extra[name], errors="coerce").reindex(rows)
                if col.notna().mean() >= EXTRA_MIN_COVERAGE:
                    z[name] = _zscore(col)
    groups = sectors.reindex(rows).fillna("不明").astype(str)
    dummies = pd.get_dummies(groups, dtype=float)
    x = pd.concat([dummies, z], axis=1).to_numpy(dtype=float)
    y = excess[rows].to_numpy(dtype=float)
    coef, *_ = np.linalg.lstsq(x, y, rcond=None)
    fitted = pd.Series(x @ coef, index=rows)
    resid = excess[rows] - fitted
    sst = float(((y - y.mean()) ** 2).sum())
    r2 = 1 - float((resid**2).sum()) / sst if sst > 0 else None
    values = {t: (float(excess[t]), float(fitted[t]), float(resid[t])) for t in tickers if t in fitted.index}
    return Residuals(values, r2, len(rows))


def stage1_extra(engine: Engine, base: date) -> pd.DataFrame | None:
    """基準日以前 ``EXTRA_MAX_AGE`` 以内の、いちばん新しい段 1 の版 2 の回の、割安さと規模 (index は銘柄)。"""
    with engine.connect() as conn:
        run = conn.execute(
            select(screen_runs.c.run_id)
            .where(
                screen_runs.c.stage == 1,
                screen_runs.c.version.like("s1-v2%"),
                screen_runs.c.base_date <= base,
                screen_runs.c.base_date >= base - EXTRA_MAX_AGE,
            )
            .order_by(screen_runs.c.base_date.desc())
            .limit(1)
        ).first()
        if run is None:
            return None
        snaps = conn.execute(
            select(screen_snapshots.c.ticker, screen_snapshots.c.factors).where(screen_snapshots.c.run_id == run.run_id)
        ).all()
    rows = {}
    for t, raw in snaps:
        f = json.loads(raw) if raw else {}
        rows[t] = {name: f.get(name) for name in RESID_EXTRA}
    return pd.DataFrame.from_dict(rows, orient="index") if rows else None


def score_resid_due(engine: Engine, bars: Bars, sectors: pd.Series, *, universe: int = UNIVERSE) -> dict[str, int]:
    """21 営業日の採点が済み、個別部分をまだ計算していないレポートを、基準日ごとにまとめて計算する。"""
    with engine.connect() as conn:
        done = select(outcomes_resid.c.report_id)
        pending = [
            dict(r._mapping)
            for r in conn.execute(
                select(
                    report_snapshots.c.report_id, report_snapshots.c.ticker, report_snapshots.c.stance,
                    report_snapshots.c.base_date, report_snapshots.c.end_date, outcomes.c.band_idio,
                )
                .join(outcomes, outcomes.c.report_id == report_snapshots.c.report_id)
                .where(report_snapshots.c.report_id.not_in(done))
            )
        ]
    if not pending:
        return {}
    counts: dict[str, int] = {}
    now = datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    tse = [p for p in pending if market_for_ticker(p["ticker"]) == TSE]
    for p in pending:
        if market_for_ticker(p["ticker"]) != TSE:
            rows.append(_unscorable(p, now, "TSE の銘柄だけ計算する"))
    if tse:
        start = min(p["base_date"] for p in tse) - timedelta(days=int(MIN_HISTORY * 1.6))
        stop = max(p["end_date"] for p in tse)
        wanted = sorted({*sectors.index, *(p["ticker"] for p in tse), scoring.TOPIX})
        close, volume = bars(wanted, start, stop)
        by_dates: dict[tuple[date, date], list[dict[str, Any]]] = {}
        for p in tse:
            by_dates.setdefault((p["base_date"], p["end_date"]), []).append(p)
        for (base, end), group in sorted(by_dates.items()):
            res = residualize(
                close, volume, sectors, base, end, [p["ticker"] for p in group], universe=universe,
                extra=stage1_extra(engine, base),
            )
            for p in group:
                rows.append(_resid_row(p, res, now))
    with engine.begin() as conn:
        conn.execute(insert(outcomes_resid), rows)
    for r in rows:
        key = "unscorable" if r["resid"] is None else "scored"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _unscorable(p: dict[str, Any], now: datetime, note: str) -> dict[str, Any]:
    return {
        "report_id": p["report_id"], "scored_at": now, "excess": None, "fitted": None, "resid": None,
        "r2": None, "n_universe": None, "band": p.get("band_idio"), "actual_resid": None, "hit_resid": None,
        "note": note,
    }


def _resid_row(p: dict[str, Any], res: Residuals, now: datetime) -> dict[str, Any]:
    if p["ticker"] not in res.values:
        return _unscorable(p, now, f"横断面で計算できない (銘柄 {res.n_universe})")
    excess, fitted, resid = res.values[p["ticker"]]
    band = p.get("band_idio")
    actual = metrics.classify(resid, band) if band is not None else None
    stance = p.get("stance")
    return {
        "report_id": p["report_id"], "scored_at": now, "excess": excess, "fitted": fitted, "resid": resid,
        "r2": res.r2, "n_universe": res.n_universe, "band": band, "actual_resid": actual,
        "hit_resid": (stance == actual) if (actual and stance in metrics.STANCES) else None, "note": None,
    }


# ---------------------------------------------------------------------------
# B2. 候補の中での比較
# ---------------------------------------------------------------------------


def stance_score(stance: str | None, confidence: str | None) -> float | None:
    """判断と確信度を 1 つの数にする (強気・高 = 1、弱気・高 = −1、中立 = 0)。"""
    if stance not in STANCE_SIGN:
        return None
    return STANCE_SIGN[stance] * CONFIDENCE_WEIGHT.get(confidence or "", CONFIDENCE_WEIGHT["medium"])


def _spearman(a: pd.Series, b: pd.Series) -> float | None:
    if a.nunique() < 2 or b.nunique() < 2:
        return None
    return float(np.corrcoef(a.rank(), b.rank())[0, 1])


def cross_week(rows: Sequence[dict[str, Any]], stance_key: str, conf_key: str, ret_key: str, *, lags: int) -> dict:
    """週ごとに、判断のスコアとリターンの順位相関と、強気と弱気の平均の差を取り、週の平均をまとめる。"""
    weeks: dict[tuple[int, int], list[tuple[float, float, str]]] = {}
    for r in rows:
        score = stance_score(r.get(stance_key), r.get(conf_key))
        ret = r.get(ret_key)
        if score is None or ret is None or r.get("base_date") is None:
            continue
        weeks.setdefault(r["base_date"].isocalendar()[:2], []).append((score, float(ret), r[stance_key]))
    ics: list[float] = []
    spreads: list[float] = []
    for _, items in sorted(weeks.items()):
        if len(items) < MIN_WEEK_NAMES:
            continue
        df = pd.DataFrame(items, columns=["s", "r", "stance"])
        ic = _spearman(df["s"], df["r"])
        if ic is None:
            continue
        ics.append(ic)
        bull, bear = df[df["stance"] == metrics.BULLISH]["r"], df[df["stance"] == metrics.BEARISH]["r"]
        if len(bull) and len(bear):
            spreads.append(float(bull.mean() - bear.mean()))
    return {"weeks": len(ics), "ic": hac_mean(ics, lags), "long_short": hac_mean(spreads, lags)}


# ---------------------------------------------------------------------------
# まとめ
# ---------------------------------------------------------------------------


def _rate(values: Sequence[bool | None]) -> dict:
    vals = [v for v in values if v is not None]
    lo, hi = metrics.wilson_interval(sum(vals), len(vals))
    return {"n": len(vals), "rate": (sum(vals) / len(vals)) if vals else None, "ci95": [lo, hi]}


def _skill(rows: Sequence[dict[str, Any]], model: str, base: str) -> float | None:
    rs = [r for r in rows if r.get(model) is not None and r.get(base)]
    if not rs:
        return None
    return 1 - sum(r[model] for r in rs) / sum(r[base] for r in rs)


def _load(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        q = (
            select(
                report_snapshots.c.report_id, report_snapshots.c.run_kind, report_snapshots.c.stance,
                report_snapshots.c.confidence, report_snapshots.c.base_date,
                report_extras.c.stance_5d, report_extras.c.confidence_5d,
                (outcomes.c.ret_abs - outcomes.c.ret_bench).label("excess_21d"), outcomes.c.hit_rel,
                outcomes_short.c.excess.label("excess_5d"), outcomes_short.c.hit_rel.label("hit_5d"),
                outcomes_short.c.brier_model.label("brier_model_5d"), outcomes_short.c.brier_base.label("brier_base_5d"),
                outcomes_resid.c.resid, outcomes_resid.c.hit_resid, outcomes_resid.c.r2,
            )
            .select_from(report_snapshots)
            .join(report_extras, report_extras.c.report_id == report_snapshots.c.report_id, isouter=True)
            .join(outcomes, outcomes.c.report_id == report_snapshots.c.report_id, isouter=True)
            .join(outcomes_short, outcomes_short.c.report_id == report_snapshots.c.report_id, isouter=True)
            .join(outcomes_resid, outcomes_resid.c.report_id == report_snapshots.c.report_id, isouter=True)
            .where(and_(report_snapshots.c.run_kind != "replay"))
        )
        return [dict(r._mapping) for r in conn.execute(q)]


def _cohort_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    short = [r for r in rows if r.get("excess_5d") is not None]
    resid = [r for r in rows if r.get("resid") is not None]
    by_stance: dict[str, float] = {}
    for stance in metrics.STANCES:
        vals = [r["resid"] for r in resid if r.get("stance") == stance]
        if vals:
            by_stance[stance] = float(np.mean(vals))
    r2s = [r["r2"] for r in resid if r.get("r2") is not None]
    return {
        "a1_short": {
            "n": len(short),
            "hit_rel": _rate([r.get("hit_5d") for r in short]),
            "brier_skill": _skill(short, "brier_model_5d", "brier_base_5d"),
            # 同じレポートの 21 営業日の判断と並べる
            "same_reports_hit_21d": _rate([r.get("hit_rel") for r in short]),
        },
        "b1_resid": {
            "n": len(resid),
            "hit_resid": _rate([r.get("hit_resid") for r in resid]),
            "mean_resid_by_stance": by_stance,
            "r2_mean": float(np.mean(r2s)) if r2s else None,
        },
        "b2_cross": {
            "21d": cross_week(rows, "stance", "confidence", "excess_21d", lags=LAGS_21D),
            "21d_resid": cross_week(rows, "stance", "confidence", "resid", lags=LAGS_21D),
            "5d": cross_week(rows, "stance_5d", "confidence_5d", "excess_5d", lags=LAGS_5D),
        },
    }


def summary(engine: Engine) -> dict[str, Any]:
    """前向きの分析と過去の日付の分析 (backfill) を分けて、A1・B1・B2 の結果をまとめる。再実行は入れない。"""
    rows = _load(engine)
    return {name: _cohort_summary([r for r in rows if cohort(r["run_kind"]) == name]) for name in ("forward", "backfill")}
