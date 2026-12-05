"""マイリストの見張り (PROPOSAL-0020 §4.6、PR6)。

毎週 1 回、マイリストの日本株の段 1 の順位 (上位からの割合) を前週の回と比べ、``WATCHLIST_ALERT_MOVE``
以上動いた銘柄を詳細に分析して、その銘柄をマイリストに入れている見張りの希望者 (``WATCHLIST_ALERT_USER_IDS``)
に送る。

- 1 人あたり週 ``WATCHLIST_ALERT_MAX_PER_USER`` 件まで (動きの大きい順)。同じ銘柄は 1 回だけ分析して全員に送る。
  1 回に分析するのは全体で ``WATCHLIST_ALERT_MAX_ANALYSES`` 銘柄まで (費用の上限)
- 分析の run_kind は ``watch``。点数が大きく動いた銘柄だけを選ぶので、利用者の分析 (user) の精度の集計に混ぜない
- 送った組 (回・利用者・銘柄) は ``SENT_LOG`` に残し、再試行で二重に送らない
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from services import database, screening_repo

import config

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
RUN_KIND = "watch"
# 前週の回は、最新の回の基準日の 7〜14 日前から探す
PREV_MIN_DAYS = 7
PREV_MAX_DAYS = 14
SENT_LOG = "watchlist_alerts.json"
KEEP_RUNS = 8


@dataclass(frozen=True)
class Move:
    user_id: str
    ticker: str
    name: str | None
    rank_prev: int
    rank_now: int
    share_prev: float  # 上位からの割合 (0 に近いほど上位)
    share_now: float

    @property
    def delta(self) -> float:
        """正なら順位が下がった (上位からの割合が増えた)。"""
        return self.share_now - self.share_prev


# 分析して (本文, チャートのパス, 銘柄名) を返す。テストで差し替える
Analyze = Callable[[str, str | None], Awaitable[Any]]
# (送り先, 前置きの文, 分析結果) を送る
Deliver = Callable[[str, str, Any], Awaitable[None]]


def find_moves(
    watchlists: dict[str, list[dict[str, Any]]],
    prev: dict[str, dict[str, Any]],
    now: dict[str, dict[str, Any]],
    *,
    n_prev: int,
    n_now: int,
    threshold: float,
    per_user: int,
    names: dict[str, str | None] | None = None,
) -> list[Move]:
    """利用者ごとに、前週から ``threshold`` 以上動いた銘柄を動きの大きい順に ``per_user`` 件まで。"""
    names = names or {}
    out: list[Move] = []
    for user_id, items in sorted(watchlists.items()):
        moves = []
        for item in items:
            t = item["ticker"]
            a, b = prev.get(t), now.get(t)
            if not a or not b or a.get("rank") is None or b.get("rank") is None or not n_prev or not n_now:
                continue
            m = Move(
                user_id=user_id,
                ticker=t,
                name=item.get("name") or names.get(t),
                rank_prev=a["rank"],
                rank_now=b["rank"],
                share_prev=a["rank"] / n_prev,
                share_now=b["rank"] / n_now,
            )
            if abs(m.delta) >= threshold:
                moves.append(m)
        moves.sort(key=lambda m: (-abs(m.delta), m.ticker))
        out.extend(moves[:per_user])
    return out


def _pct(share: float) -> str:
    return f"上位 {max(1, round(share * 100))}%"


def alert_text(move: Move, *, base_prev: str, base_now: str) -> str:
    label = f"{move.name} ({move.ticker})" if move.name else move.ticker
    direction = "下がりました" if move.delta > 0 else "上がりました"
    return (
        f"👀 マイリストの {label} の、日本株の数値の点数の順位が{direction}。\n"
        f"{base_prev}: {move.rank_prev} 位 ({_pct(move.share_prev)}) → {base_now}: {move.rank_now} 位 ({_pct(move.share_now)})\n"
        "詳細に分析しました。続けて結果をお送りします。\n"
        "※ 統計的な点数の変化のお知らせで、投資助言・売買の推奨ではありません。"
    )


class SentLog:
    """送った (回・利用者・銘柄) を残す。再試行で二重に送らないため。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            self._data: dict[str, list[str]] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    def sent(self, run_id: int, user_id: str, ticker: str) -> bool:
        return f"{user_id}:{ticker}" in self._data.get(str(run_id), [])

    def mark(self, run_id: int, user_id: str, ticker: str) -> None:
        key = str(run_id)
        data = {**self._data, key: sorted({*self._data.get(key, []), f"{user_id}:{ticker}"})}
        keep = sorted(data, key=int)[-KEEP_RUNS:]
        self._data = {k: data[k] for k in keep}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)


async def _scores(run_id: int) -> dict[str, dict[str, Any]]:
    return {s["ticker"]: s for s in await screening_repo.load_scores(run_id)}


async def run_watchlist_alerts(
    today: date | None = None,
    *,
    analyze: Analyze | None = None,
    deliver: Deliver | None = None,
    sent_log: SentLog | None = None,
) -> dict[str, Any]:
    """1 回分の見張り。結果の要約を返す。分析に失敗した銘柄があれば最後に例外を出す (再試行で続きから)。"""
    s = config.settings
    today = today or datetime.now(JST).date()
    users = s.watchlist_alert_user_id_list
    if not users:
        return {"skipped": True, "reason": "WATCHLIST_ALERT_USER_IDS が空"}
    now_run = await screening_repo.latest_run(1)
    if now_run is None or date.fromisoformat(now_run["base_date"]) < today - timedelta(days=s.screener_max_age_days):
        return {"skipped": True, "reason": "段 1 の新しい回がない"}
    base_now = date.fromisoformat(now_run["base_date"])
    prev_run = await screening_repo.latest_run_between(
        1, (base_now - timedelta(days=PREV_MAX_DAYS)).isoformat(), (base_now - timedelta(days=PREV_MIN_DAYS)).isoformat()
    )
    if prev_run is None:
        return {"skipped": True, "reason": "前週の段 1 の回がない", "base_date": now_run["base_date"]}

    watchlists = {u: await database.get_watchlist(u) for u in users}
    moves = find_moves(
        watchlists,
        await _scores(prev_run["id"]),
        await _scores(now_run["id"]),
        n_prev=prev_run["n_scored"],
        n_now=now_run["n_scored"],
        threshold=s.watchlist_alert_move,
        per_user=s.watchlist_alert_max_per_user,
    )
    log = sent_log or SentLog(Path(s.data_dir) / SENT_LOG)
    pending = [m for m in moves if not log.sent(now_run["id"], m.user_id, m.ticker)]
    tickers = list(dict.fromkeys(m.ticker for m in sorted(pending, key=lambda m: -abs(m.delta))))
    over = tickers[s.watchlist_alert_max_analyses :]
    tickers = tickers[: s.watchlist_alert_max_analyses]
    if over:
        logger.warning("watchlist alert: 分析の上限を超えた銘柄は送りません: %s", over)

    analyze = analyze or _default_analyze
    deliver = deliver or _default_deliver
    failed: list[str] = []
    sent = 0
    for ticker in tickers:
        group = [m for m in pending if m.ticker == ticker]
        try:
            result = await analyze(ticker, group[0].name)
        except Exception:
            logger.exception("watchlist alert: %s の分析に失敗しました", ticker)
            failed.append(ticker)
            continue
        for m in group:
            try:
                await deliver(m.user_id, alert_text(m, base_prev=prev_run["base_date"], base_now=now_run["base_date"]), result)
            except Exception:
                logger.exception("watchlist alert: %s を送れませんでした", ticker)
                failed.append(ticker)
                continue
            log.mark(now_run["id"], m.user_id, ticker)
            sent += 1
    summary = {
        "base_date": now_run["base_date"],
        "prev_base_date": prev_run["base_date"],
        "moves": len(moves),
        "analyzed": len(tickers) - len({*failed} & set(tickers)),
        "sent": sent,
        "skipped_over_limit": over,
    }
    logger.info("watchlist alert: %s", summary)
    if failed:
        raise RuntimeError(f"マイリストの見張り: {len(set(failed))} 銘柄で失敗しました ({', '.join(sorted(set(failed)))})")
    return summary


async def _default_analyze(ticker: str, name: str | None) -> Any:
    from models.stock import AnalysisRequest
    from services import line_handler
    from services.analysis_limiter import get_analysis_slots

    from agents.orchestrator import AnalysisContext

    slots = get_analysis_slots()
    async with slots.slot():
        try:
            result = await line_handler.analyze_with_context(
                AnalysisRequest(query=ticker, period="3mo"), AnalysisContext(run_kind=RUN_KIND, company_name=name)
            )
        except Exception:
            slots.record_result(ok=False)
            raise
        slots.record_result(ok=True)
    return result


async def _default_deliver(to: str, preface: str, result: Any) -> None:
    from services import line_handler
    from services.line_client import get_line_bot_client

    client = get_line_bot_client()
    if client is None:
        raise RuntimeError("LINE が設定されていません")
    deps = line_handler.HandlerDeps(line_client=client, schedule_background=lambda f: None)
    await client.push_text(to=to, text=preface)
    await line_handler.deliver_analysis(deps, to=to, result=result)


__all__ = ["Move", "SentLog", "alert_text", "find_moves", "run_watchlist_alerts"]
