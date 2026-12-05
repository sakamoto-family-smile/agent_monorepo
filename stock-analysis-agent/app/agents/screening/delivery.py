"""絞り込みの結果を利用者に見せる形にする (PROPOSAL-0020 §4.6、PR6)。

- 「スクリーニング」: 保存した段 1 の上位を、因子の内訳 (上位何 % か) と一緒に返す。その場で株価を取らない
- 「スクリーニング マイ」: マイリストの銘柄の段 1 の順位
- 「今週の注目銘柄」: 段 3 の上位のレポートを、選ばれた理由 (段 1 の強い因子・段 2 の理由) と一緒に
- 分析への添え書き: 利用者が分析を頼んだ銘柄の段 1 の順位と主な因子

どれも統計的な絞り込みの結果で投資助言ではないので、見せるときは必ず ``PICKS_DISCLAIMER`` か
``SCREEN_DISCLAIMER`` を添える。
"""

from __future__ import annotations

import logging
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from services import database, screening_repo

import config

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
# 段 3 の回がこれより古ければ「今週の注目銘柄」に使わない
PICKS_MAX_AGE_DAYS = 7
# 因子の内訳に出すのは、上位からこの割合までに入った因子だけ (強い因子)
HIGHLIGHT_MAX_SHARE = 0.30
HIGHLIGHT_COUNT = 2

# 利用者に見せる因子の言い方 (どれも値が大きいほど点数が高くなる向き)
FACTOR_PHRASES = {
    "momentum_12_1": "1 年の上昇の勢い",
    "reversal_1m": "直近 1 か月の下げ (反発狙い)",
    "high_52w": "52 週高値に近い",
    "low_vol_60d": "値動きが小さい",
    "volume_trend": "出来高の伸び",
    "earnings_yield": "PER が低い (割安)",
    "book_yield": "PBR が低い (割安)",
    "roe": "ROE が高い",
    "margin_change": "利益率の改善",
    "profit_growth": "営業利益の伸び",
}

SCREEN_DISCLAIMER = (
    "※ 株価と決算の数字だけで機械的に付けた点数の順位です。投資助言・売買の推奨ではありません。"
    "この点数が当たるかは検証中です。投資判断はご自身の責任でお願いします。"
)
PICKS_DISCLAIMER = (
    "※ 日本株 約 1000 銘柄を、数値の点数 → 軽い AI → 詳細レポートの順に機械的に絞り込んだ結果です。"
    "投資助言・売買の推奨ではありません。各段が本当に効いているかは、21 営業日後の答え合わせで検証中です。"
    "投資判断はご自身の責任でお願いします。"
)


@dataclass(frozen=True)
class ScreenItem:
    ticker: str
    name: str | None
    rank: int | None
    n_scored: int
    score: float | None
    highlights: tuple[str, ...] = ()

    @property
    def top_share(self) -> float | None:
        """上位からの割合 (1 位が 0 に近い)。"""
        return None if self.rank is None or not self.n_scored else self.rank / self.n_scored


@dataclass(frozen=True)
class StoredScreen:
    base_date: str
    n_universe: int
    n_scored: int
    items: tuple[ScreenItem, ...]
    missing: tuple[str, ...] = ()  # マイリストのうち、ユニバースに入っていない銘柄


@dataclass(frozen=True)
class Pick:
    ticker: str
    name: str | None
    rank: int | None
    verdict: str | None  # 例「強気 / 確信度: 高」
    stage2_reason: str | None
    highlights: tuple[str, ...] = ()
    report_text: str | None = None


@dataclass(frozen=True)
class WeeklyPicks:
    run_id: int
    base_date: str
    picks: tuple[Pick, ...] = field(default_factory=tuple)


def _today() -> date:
    return datetime.now(JST).date()


def factor_shares(scores: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """銘柄ごと・因子ごとの「上位からの割合」(0 に近いほど強い)。値のない因子は入れない。"""
    values: dict[str, list[tuple[float, str]]] = {}
    for s in scores:
        for name, v in (s.get("factors") or {}).items():
            if name in FACTOR_PHRASES and isinstance(v, (int, float)):
                values.setdefault(name, []).append((float(v), s["ticker"]))
    out: dict[str, dict[str, float]] = {}
    for name, pairs in values.items():
        vals = sorted(v for v, _ in pairs)
        n = len(vals)
        for v, ticker in pairs:
            # 同じ値は同じ割合 (その値以上の銘柄の数で数える。全銘柄が同じ値なら 100% で強い因子にならない)
            out.setdefault(ticker, {})[name] = (n - bisect_left(vals, v)) / n
    return out


def highlights(shares: dict[str, float], n: int = HIGHLIGHT_COUNT) -> tuple[str, ...]:
    """強い因子を ``n`` 個まで、「値動きが小さい (上位 8%)」の形で。"""
    strong = sorted((share, name) for name, share in shares.items() if share <= HIGHLIGHT_MAX_SHARE)
    return tuple(f"{FACTOR_PHRASES[name]} (上位 {max(1, round(share * 100))}%)" for share, name in strong[:n])


async def _latest_stage1(today: date) -> dict[str, Any] | None:
    run = await screening_repo.latest_run(1)
    if run is None:
        return None
    if date.fromisoformat(run["base_date"]) < today - timedelta(days=config.settings.screener_max_age_days):
        logger.info("stored screen: 段 1 の最新の回 (%s) が古いので使いません", run["base_date"])
        return None
    return run


async def _names(universe_version: str) -> dict[str, str | None]:
    return {m["ticker"]: m.get("name") for m in await screening_repo.load_universe(universe_version)}


def _item(s: dict[str, Any], names: dict[str, str | None], n_scored: int, shares: dict[str, dict[str, float]]) -> ScreenItem:
    return ScreenItem(
        ticker=s["ticker"],
        name=names.get(s["ticker"]),
        rank=s.get("rank"),
        n_scored=n_scored,
        score=s.get("score"),
        highlights=highlights(shares.get(s["ticker"], {})),
    )


async def stored_screen(top_n: int = 10, today: date | None = None) -> StoredScreen | None:
    """保存した段 1 の上位 ``top_n``。新しい回がなければ None (呼び出し側はその場の取得に戻す)。"""
    run = await _latest_stage1(today or _today())
    if run is None:
        return None
    scores = await screening_repo.load_scores(run["id"])
    names = await _names(run["universe_version"])
    shares = factor_shares(scores)
    top = [s for s in scores if s.get("rank") is not None][:top_n]
    return StoredScreen(
        base_date=run["base_date"],
        n_universe=run["n_universe"],
        n_scored=run["n_scored"],
        items=tuple(_item(s, names, run["n_scored"], shares) for s in top),
    )


async def stored_watchlist(tickers: list[str], today: date | None = None) -> StoredScreen | None:
    """マイリストの銘柄の段 1 の順位 (順位の高い順)。ユニバースにない銘柄は ``missing`` に。"""
    run = await _latest_stage1(today or _today())
    if run is None:
        return None
    scores = await screening_repo.load_scores(run["id"])
    names = await _names(run["universe_version"])
    shares = factor_shares(scores)
    by_ticker = {s["ticker"]: s for s in scores}
    found = sorted(
        (by_ticker[t] for t in tickers if t in by_ticker),
        key=lambda s: (s.get("rank") is None, s.get("rank") or 0),
    )
    return StoredScreen(
        base_date=run["base_date"],
        n_universe=run["n_universe"],
        n_scored=run["n_scored"],
        items=tuple(_item(s, names, run["n_scored"], shares) for s in found),
        missing=tuple(t for t in tickers if t not in by_ticker),
    )


def rank_phrase(item: ScreenItem) -> str:
    """「987 銘柄中 12 位 (上位 2%)」。点数がなければ「点数なし」。"""
    if item.rank is None or item.top_share is None:
        return "点数なし (データ不足)"
    return f"{item.n_scored} 銘柄中 {item.rank} 位 (上位 {max(1, round(item.top_share * 100))}%)"


def format_screen_text(screen: StoredScreen, *, title: str) -> str:
    lines = [f"{title} (基準日 {screen.base_date}、{screen.n_scored} 銘柄に点数)"]
    for item in screen.items:
        label = f"{item.name} ({item.ticker})" if item.name else item.ticker
        extra = f" — {'、'.join(item.highlights)}" if item.highlights else ""
        lines.append(f"・{label}: {rank_phrase(item)}{extra}")
    if screen.missing:
        lines.append("対象外 (日本株 約 1000 銘柄に入っていない): " + ", ".join(screen.missing))
    return "\n".join(lines) + f"\n\n{SCREEN_DISCLAIMER}"


async def screen_note(ticker: str, today: date | None = None) -> str | None:
    """分析への添え書き。段 1 の新しい回にその銘柄がなければ None。"""
    screen = await stored_watchlist([ticker], today)
    if screen is None or not screen.items:
        return None
    item = screen.items[0]
    text = f"📎 参考: 日本株の数値の点数 (基準日 {screen.base_date}) で {rank_phrase(item)}。"
    if item.highlights:
        text += f"\n強い因子: {'、'.join(item.highlights)}"
    return text + f"\n{SCREEN_DISCLAIMER}"


async def weekly_picks(today: date | None = None) -> WeeklyPicks | None:
    """直近の段 3 の回の上位 (対照は除く)。新しい回がなければ None。"""
    today = today or _today()
    run = await screening_repo.latest_run(3)
    if run is None or date.fromisoformat(run["base_date"]) < today - timedelta(days=PICKS_MAX_AGE_DAYS):
        return None
    stage3 = await screening_repo.load_scores(run["id"])
    names = await _names(run["universe_version"])
    stage2_reason: dict[str, str | None] = {}
    shares: dict[str, dict[str, float]] = {}
    stage2_run = await screening_repo.get_run(run["source_run_id"]) if run.get("source_run_id") else None
    if stage2_run is not None:
        stage2_reason = {s["ticker"]: s.get("reason") for s in await screening_repo.load_scores(stage2_run["id"])}
        if stage2_run.get("source_run_id"):
            shares = factor_shares(await screening_repo.load_scores(stage2_run["source_run_id"]))
    texts: dict[str, str | None] = {}
    if stage2_run is not None:
        from agents.screening.stage3 import VERSION as STAGE3_VERSION

        texts = {
            r["ticker"]: r.get("report_text")
            for r in await database.list_reports_by_tag(f"{STAGE3_VERSION}:{stage2_run['id']}")
        }
    picks = [s for s in stage3 if s.get("selected") and not s.get("control")]
    return WeeklyPicks(
        run_id=run["id"],
        base_date=run["base_date"],
        picks=tuple(
            Pick(
                ticker=s["ticker"],
                name=names.get(s["ticker"]),
                rank=s.get("rank"),
                verdict=s.get("reason"),
                stage2_reason=stage2_reason.get(s["ticker"]),
                highlights=highlights(shares.get(s["ticker"], {})),
                report_text=texts.get(s["ticker"]),
            )
            for s in picks
        ),
    )


def format_picks_text(picks: WeeklyPicks) -> str:
    lines = [f"📰 今週の注目銘柄 (基準日 {picks.base_date})"]
    for i, p in enumerate(picks.picks, start=1):
        label = f"{p.name} ({p.ticker})" if p.name else p.ticker
        lines.append(f"{i}. {label}: {p.verdict or '判断なし'}")
        reasons = [*p.highlights, *([p.stage2_reason] if p.stage2_reason else [])]
        if reasons:
            lines.append("   選ばれた理由: " + " / ".join(r[:80] for r in reasons))
    return "\n".join(lines) + f"\n\n{PICKS_DISCLAIMER}"


__all__ = [
    "FACTOR_PHRASES",
    "PICKS_DISCLAIMER",
    "SCREEN_DISCLAIMER",
    "Pick",
    "ScreenItem",
    "StoredScreen",
    "WeeklyPicks",
    "factor_shares",
    "format_picks_text",
    "format_screen_text",
    "highlights",
    "rank_phrase",
    "screen_note",
    "stored_screen",
    "stored_watchlist",
    "weekly_picks",
]
