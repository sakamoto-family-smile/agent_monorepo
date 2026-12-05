"""仮想売買の計算 (PROPOSAL-0019 §3.2・§4.2)。外部に触れない純粋な関数だけを置く。

約定と決済の決まり (版 1):

- 買い・売りの値は、分析の時刻 (``created_at``) より後の最初の東証の始値 (場中の分析でも当日の値は使わない)
- 決済は 0018 の採点と同じ日 (基準日から 21 営業日後) の終値。まだ来ていなければ直近の終値で評価する
- 売買の費用は片道 ``cost_bps``、空売り (ヘッジの売りも含む) には貸株料 ``short_fee`` (年率、暦日で日割り)
- 株数は ``lot`` 株単位に切り捨てる。0 株になったら買わない (`long_only` では残りを 1306.T で持つ)

パネルは同じ日に約定する分析を 1 つの組にし、元本の 1/4 を組に割り当てる (21 営業日保有なので約 4 組が重なる)。
組の中は銘柄ごとに等しい枠 (組の資金 ÷ 銘柄数) を持つ。利用者の分析は 1 件ごとに一定額の枠を持つ。
組の資金は元本の 1/4 の定額で、損益を次の組に回さない (複利にしない)。
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from llm_eval.calendar import TSE, add_business_days
from llm_eval.metrics import beta as regression_beta
from llm_eval.prices import TOPIX

JST = ZoneInfo("Asia/Tokyo")
MARKET_OPEN = time(9, 0)
HORIZON = 21
COHORTS = 4  # 21 営業日保有で毎週入れ替えると約 4 組が重なる
BETA_DAYS = 250
BETA_MIN_DAYS = 60
BETA_RANGE = (0.0, 3.0)
# 決済日の終値が欠けていたら、この営業日数までは直前の終値を使う
FILL_LIMIT = 3

BULLISH, NEUTRAL, BEARISH = "bullish", "neutral", "bearish"
STANCE_SIGN = {BULLISH: 1, NEUTRAL: 0, BEARISH: -1}

# 組 (同じ日に約定する分析) ごとに元本の 1/4 を割り当てる範囲。利用者の分析は 1 件ごとに一定額
COHORT_SCOPES = ("panel", "funnel", "screen_s1", "screen_s2")

# Bars: 銘柄 → DataFrame (列 open / close、index は date の昇順)
Bars = dict[str, pd.DataFrame]


@dataclass(frozen=True)
class Signal:
    report_id: int
    ticker: str
    created_at: datetime  # タイムゾーンつき
    stance: str
    confidence: str | None
    scope: str  # panel / user / funnel / screen_s1 / screen_s2
    base_date: date | None = None
    end_date: date | None = None


@dataclass(frozen=True)
class Costs:
    cost_bps: float = 10.0
    short_fee: float = 0.0115
    lot: int = 1


@dataclass(frozen=True)
class Strategy:
    name: str
    version: int
    kind: str  # long_only / long_short / equal / topix
    weights: dict[str, float] = field(default_factory=dict)
    scopes: tuple[str, ...] = ("panel",)

    def weight(self, confidence: str | None) -> float:
        return float(self.weights.get(confidence or "", self.weights.get("medium", 1.0)))


@dataclass(frozen=True)
class Execution:
    """1 件の分析の約定と決済 (戦略によらない部分)。"""

    signal: Signal
    cohort: date  # 約定日
    entry_date: date
    exit_date: date  # 決済日 (まだ来ていなければ予定日)
    closed: bool
    open_stock: float
    open_topix: float
    exit_stock: float  # 決済の終値 (まだなら直近の終値)
    exit_topix: float
    base_close: float | None  # 基準日 (約定日の前の営業日) の終値
    beta: float

    @property
    def ret(self) -> float:
        return self.exit_stock / self.open_stock - 1

    @property
    def ret_topix(self) -> float:
        return self.exit_topix / self.open_topix - 1


@dataclass(frozen=True)
class Leg:
    report_id: int
    cohort: date
    ticker: str
    role: str  # signal / hedge / fill
    side: int
    shares: float
    entry_date: date
    entry_price: float
    exit_date: date
    exit_price: float
    closed: bool
    cost_entry: float
    cost_exit: float  # 決済の費用 (持ち続けている間は 0)
    fee: float  # 貸株料 (決済日、または評価日まで)
    gap: float | None
    pnl: float  # 費用と貸株料を引いた後

    @property
    def notional(self) -> float:
        return self.shares * self.entry_price

    @property
    def cost(self) -> float:
        return self.cost_entry + self.cost_exit

    @property
    def end_date(self) -> date:
        """損益が動く最後の日 (決済日、まだなら評価日)。"""
        return self.exit_date if self.closed else self.mark_date

    mark_date: date | None = None


def entry_date_for(created_at: datetime, days: Sequence[date]) -> date | None:
    """``created_at`` より後に始まる最初の取引日 (東証の 9:00 JST の寄り付き)。なければ None。"""
    for d in days:
        if datetime.combine(d, MARKET_OPEN, tzinfo=JST) > created_at:
            return d
    return None


def _value_on(frame: pd.DataFrame, column: str, day: date) -> float | None:
    if day not in frame.index:
        return None
    v = frame.at[day, column]
    return float(v) if pd.notna(v) and v > 0 else None


def _close_on_or_before(frame: pd.DataFrame, day: date) -> tuple[date, float] | None:
    s = frame["close"].dropna()
    s = s[s.index <= day]
    if s.empty:
        return None
    return s.index[-1], float(s.iloc[-1])


def _beta(stock: pd.DataFrame, topix: pd.DataFrame, before: date) -> float:
    joined = pd.concat({"s": stock["close"], "b": topix["close"]}, axis=1).dropna()
    joined = joined[joined.index < before].iloc[-(BETA_DAYS + 1) :]
    rets = joined.pct_change().dropna()
    if len(rets) < BETA_MIN_DAYS:
        return 1.0
    return float(np.clip(regression_beta(rets["s"].to_numpy(), rets["b"].to_numpy()), *BETA_RANGE))


def execute(signals: Sequence[Signal], bars: Bars, as_of: date) -> tuple[list[Execution], dict[int, str]]:
    """分析ごとの約定日・決済日・値を決める。約定できなかった分析は理由を返す。

    ``as_of`` はデータのある最後の日。取引日は 1306.T の日足のある日とする。
    """
    topix = bars.get(TOPIX)
    skipped: dict[int, str] = {}
    if topix is None or topix.empty:
        return [], {s.report_id: "no_topix" for s in signals}
    days = [d for d in topix.index if d <= as_of and pd.notna(topix.at[d, "open"])]
    out: list[Execution] = []
    for sig in signals:
        if sig.stance not in STANCE_SIGN:
            skipped[sig.report_id] = "no_stance"
            continue
        entry = entry_date_for(sig.created_at, days)
        if entry is None:
            skipped[sig.report_id] = "pending"  # 次の寄り付きがまだ来ていない
            continue
        stock = bars.get(sig.ticker)
        open_stock = _value_on(stock, "open", entry) if stock is not None else None
        open_topix = _value_on(topix, "open", entry)
        if open_stock is None or open_topix is None:
            skipped[sig.report_id] = "no_open"
            continue
        target = sig.end_date if sig.end_date and sig.end_date > entry else None
        target = target or add_business_days(entry, HORIZON - 1, TSE)
        closed = target <= as_of
        mark_day = target if closed else as_of
        s_close = _close_on_or_before(stock, mark_day)
        t_close = _close_on_or_before(topix, mark_day)
        if s_close is None or t_close is None or s_close[0] < entry:
            skipped[sig.report_id] = "no_close"
            continue
        if closed and len([d for d in days if s_close[0] < d <= target]) > FILL_LIMIT:
            skipped[sig.report_id] = "no_close"
            continue
        prev = [d for d in days if d < entry]
        base = _close_on_or_before(stock, prev[-1]) if prev else None
        out.append(
            Execution(
                signal=sig,
                cohort=entry,
                entry_date=entry,
                exit_date=target,
                closed=closed,
                open_stock=open_stock,
                open_topix=open_topix,
                exit_stock=s_close[1],
                exit_topix=t_close[1],
                base_close=base[1] if base else None,
                beta=_beta(stock, topix, entry),
            )
        )
    return out, skipped


def slots_for(executions: Sequence[Execution], scope: str, capital: float, notional: float) -> dict[int, float]:
    """分析ごとの枠 (円)。パネルなどは組の資金 (元本の 1/4) を組の銘柄数で割る。利用者は 1 件ごとに一定額。"""
    if scope not in COHORT_SCOPES:
        return {e.signal.report_id: notional for e in executions}
    sizes: dict[date, int] = defaultdict(int)
    for e in executions:
        sizes[e.cohort] += 1
    return {e.signal.report_id: capital / COHORTS / sizes[e.cohort] for e in executions}


def _leg(
    e: Execution, ticker: str, role: str, side: int, amount: float, as_of: date, costs: Costs
) -> Leg | None:
    stock = ticker != TOPIX
    entry_price = e.open_stock if stock else e.open_topix
    exit_price = e.exit_stock if stock else e.exit_topix
    lot = max(1, costs.lot)
    shares = math.floor(amount / (entry_price * lot) + 1e-9) * lot
    if shares <= 0:
        return None
    rate = costs.cost_bps / 10_000
    cost_entry = rate * shares * entry_price
    cost_exit = rate * shares * exit_price if e.closed else 0.0
    held = ((e.exit_date if e.closed else as_of) - e.entry_date).days
    fee = costs.short_fee * shares * entry_price * held / 365 if side < 0 else 0.0
    gap = None
    if role == "signal" and e.base_close:
        gap = -side * shares * (entry_price - e.base_close)
    pnl = side * shares * (exit_price - entry_price) - cost_entry - cost_exit - fee
    return Leg(
        report_id=e.signal.report_id,
        cohort=e.cohort,
        ticker=ticker,
        role=role,
        side=side,
        shares=float(shares),
        entry_date=e.entry_date,
        entry_price=entry_price,
        exit_date=e.exit_date,
        exit_price=exit_price,
        closed=e.closed,
        cost_entry=cost_entry,
        cost_exit=cost_exit,
        fee=fee,
        gap=gap,
        pnl=pnl,
        mark_date=as_of,
    )


def build_legs(
    strategy: Strategy,
    executions: Sequence[Execution],
    scope: str,
    as_of: date,
    costs: Costs,
    capital: float,
    notional: float,
) -> list[Leg]:
    """戦略の決まりで、分析ごとの持ち高 (銘柄・ヘッジ・残りの 1306.T) を作る。"""
    slots = slots_for(executions, scope, capital, notional)
    legs: list[Leg] = []
    for e in executions:
        slot = slots[e.signal.report_id]
        sign = STANCE_SIGN[e.signal.stance]
        w = strategy.weight(e.signal.confidence)
        made: list[Leg | None] = []
        if strategy.kind == "topix":
            made.append(_leg(e, TOPIX, "fill", 1, slot, as_of, costs))
        elif strategy.kind == "equal":
            main = _leg(e, e.signal.ticker, "signal", 1, slot, as_of, costs)
            used = main.notional if main else 0.0
            made += [main, _leg(e, TOPIX, "fill", 1, slot - used, as_of, costs)]
        elif strategy.kind == "long_only":
            main = _leg(e, e.signal.ticker, "signal", 1, slot * w, as_of, costs) if sign > 0 else None
            used = main.notional if main else 0.0
            made += [main, _leg(e, TOPIX, "fill", 1, slot - used, as_of, costs)]
        elif strategy.kind == "long_short":
            if sign != 0:
                main = _leg(e, e.signal.ticker, "signal", sign, slot * w, as_of, costs)
                if main is not None:
                    made += [main, _leg(e, TOPIX, "hedge", -sign, main.notional * e.beta, as_of, costs)]
        else:
            raise ValueError(f"unknown strategy kind: {strategy.kind}")
        legs += [leg for leg in made if leg is not None]
    return legs


def nav_series(legs: Sequence[Leg], bars: Bars, capital: float, as_of: date) -> pd.DataFrame:
    """毎日の評価額 (元本 + 決済済みと評価中の損益)。列 nav / gross / positions、index は取引日。

    約定日は始値から終値までの損益が入る。費用は約定日・決済日に、貸株料は暦日で日割りして引く。
    """
    columns = ["nav", "gross", "positions"]
    if not legs:
        return pd.DataFrame(columns=columns)
    topix = bars[TOPIX]["close"].dropna()
    start = min(leg.entry_date for leg in legs)
    days = [d for d in topix.index if start <= d <= as_of]
    idx = pd.Index(days)
    day = np.array(days, dtype="datetime64[D]")
    pnl = np.zeros(len(days))
    gross = np.zeros(len(days))
    positions = np.zeros(len(days), dtype=int)
    closes: dict[str, np.ndarray] = {}
    for leg in legs:
        if leg.ticker not in closes:
            closes[leg.ticker] = bars[leg.ticker]["close"].reindex(idx).ffill().to_numpy(dtype=float)
        c = closes[leg.ticker]
        entry, end = np.datetime64(leg.entry_date), np.datetime64(leg.end_date)
        started = day >= entry
        live = started & ((day < end) if leg.closed else np.ones(len(days), bool))
        done = (day >= end) if leg.closed else np.zeros(len(days), bool)
        mark = np.where(np.isnan(c), leg.entry_price, c)
        span = max(1, (leg.end_date - leg.entry_date).days)
        held = np.clip((np.minimum(day, end) - entry).astype(int), 0, None)
        accrued = leg.fee * held / span
        running = leg.side * leg.shares * (mark - leg.entry_price) - leg.cost_entry - accrued
        pnl += np.where(live, running, 0.0) + np.where(done, leg.pnl, 0.0)
        gross += np.where(live, leg.shares * mark, 0.0)
        positions += live.astype(int)
    return pd.DataFrame({"nav": capital + pnl, "gross": gross, "positions": positions}, index=idx)
