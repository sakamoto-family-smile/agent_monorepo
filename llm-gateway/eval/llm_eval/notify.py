"""LINE への通知。LINE のトークンはエージェントにだけ置き、llm-eval は内部 API に文面を預ける。

    POST {AGENT_API_URL}/internal/notify  {"text": "..."}  → HEALTH_NOTIFY_USER_IDS に送られる
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import httpx
from sqlalchemy import select, update
from sqlalchemy.engine import Engine

from llm_eval.checks import problems
from llm_eval.db import report_checks, report_snapshots

log = logging.getLogger(__name__)

MAX_CHARS = 4800  # LINE の上限 5000 文字に余裕を持たせる
MAX_LISTED = 10

Notify = Callable[[str], bool]


def truncate(text: str, limit: int = MAX_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 2] + "\n…"


def agent_notifier(client: httpx.Client) -> Notify:
    """エージェントの内部 API で送る。送れたら True。"""

    def send(text: str) -> bool:
        try:
            resp = client.post("/internal/notify", json={"text": truncate(text)})
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("notify failed: %s", exc)
            return False
        return True

    return send


def log_notifier(text: str) -> bool:
    """通知を切っているときの代わり。ログに残すだけ。"""
    log.info("notice (not sent):\n%s", text)
    return True


def notify_report_problems(engine: Engine, notify: Notify) -> int:
    """取り込みの検査で問題が見つかったレポートを、まとめて 1 通で知らせる。知らせた件数を返す。"""
    with engine.connect() as conn:
        rows = conn.execute(
            select(report_checks, report_snapshots.c.ticker, report_snapshots.c.run_kind)
            .join(report_snapshots, report_snapshots.c.report_id == report_checks.c.report_id)
            .where(report_checks.c.notified.is_(False))
            .order_by(report_checks.c.report_id)
        ).all()
    found = []
    for row in rows:
        m = dict(row._mapping)
        m["detail"] = json.loads(m["detail"]) if m.get("detail") else {}
        issues = problems(m)
        if issues:
            found.append((m, issues))
    ids = [dict(r._mapping)["report_id"] for r in rows]
    if found:
        lines = [f"[株価分析の評価] レポートの検査で {len(found)} 件の問題"]
        for m, issues in found[:MAX_LISTED]:
            lines.append(f"・#{m['report_id']} {m['ticker']} ({m['run_kind']}): " + " / ".join(issues))
        if len(found) > MAX_LISTED:
            lines.append(f"ほか {len(found) - MAX_LISTED} 件")
        if not notify("\n".join(lines)):
            return 0  # 送れなければ次の取り込みでもう一度送る
    if ids:
        with engine.begin() as conn:
            conn.execute(
                update(report_checks).where(report_checks.c.report_id.in_(ids)).values(notified=True)
            )
    return len(found)
