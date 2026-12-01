"""予測帯を外れ、要因が「不明」だった分析を、期間中のニュースで調べる (PROPOSAL-0018 §4.6「個別のニュース」)。

調べるのはエージェント (`POST /internal/news-cause`)。gateway の軽いモデルと Brave Search はエージェントの
設定にあり、llm-eval は銘柄と期間を渡して 1 行の答えを受け取るだけにする (鍵を llm-eval に置かない)。

見つかれば `disturbances.primary_cause` を `news` にし、答えを `detail.news` に残す。見つからなくても
`detail.news` に残して、同じ分析を二度調べない。Langfuse の `miss_cause` は送り直す (id が同じなので上書き)。
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from sqlalchemy import and_, select, update
from sqlalchemy.engine import Engine

from llm_eval.db import disturbances, outcomes, report_snapshots

log = logging.getLogger(__name__)

DEFAULT_MAX_PER_RUN = 10
TIMEOUT_SECONDS = 300.0


def targets(engine: Engine, limit: int) -> list[dict[str, Any]]:
    """予測帯を外れ、要因が unknown で、まだニュースを調べていない分析 (新しい順)。"""
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                report_snapshots.c.report_id,
                report_snapshots.c.ticker,
                report_snapshots.c.company_name,
                report_snapshots.c.base_date,
                report_snapshots.c.end_date,
                outcomes.c.ret_abs,
                outcomes.c.ret_bench,
                disturbances.c.detail,
            )
            .join(outcomes, outcomes.c.report_id == report_snapshots.c.report_id)
            .join(disturbances, disturbances.c.report_id == report_snapshots.c.report_id)
            .where(and_(outcomes.c.band_hit_80.is_(False), disturbances.c.primary_cause == "unknown"))
            .order_by(report_snapshots.c.end_date.desc())
        ).all()
    out = []
    for r in rows:
        m = dict(r._mapping)
        detail = json.loads(m["detail"]) if m.get("detail") else {}
        if "news" in detail:
            continue
        m["detail"] = detail
        out.append(m)
        if len(out) >= limit:
            break
    return out


def ask(client: httpx.Client, target: dict[str, Any]) -> dict[str, Any] | None:
    """エージェントに調べてもらう。失敗したら None (次の回にもう一度)。"""
    excess = None
    if target.get("ret_abs") is not None and target.get("ret_bench") is not None:
        excess = float(target["ret_abs"]) - float(target["ret_bench"])
    body = {
        "ticker": target["ticker"],
        "company_name": target.get("company_name") or target["ticker"],
        "start": target["base_date"].isoformat(),
        "end": target["end_date"].isoformat(),
        "excess_return": excess,
    }
    try:
        resp = client.post("/internal/news-cause", json=body, timeout=TIMEOUT_SECONDS)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("news cause failed for #%s: %s", target["report_id"], exc)
        return None
    data = resp.json()
    cause = data.get("cause")
    return {
        "cause": str(cause)[:200] if cause else None,
        "category": data.get("category"),
        "sources": [str(u) for u in (data.get("sources") or [])][:3],
    }


def record(engine: Engine, target: dict[str, Any], answer: dict[str, Any]) -> None:
    detail = {**target["detail"], "news": answer}
    values: dict[str, Any] = {"detail": json.dumps(detail, ensure_ascii=False)}
    if answer.get("cause"):
        values["primary_cause"] = "news"
    with engine.begin() as conn:
        conn.execute(update(disturbances).where(disturbances.c.report_id == target["report_id"]).values(**values))
        if answer.get("cause"):
            # miss_cause を送り直す (Langfuse のスコアは (レポート, 名前) の id なので上書きになる)
            conn.execute(
                update(outcomes).where(outcomes.c.report_id == target["report_id"]).values(langfuse_posted=False)
            )


def run(engine: Engine, client: httpx.Client, limit: int = DEFAULT_MAX_PER_RUN) -> dict[str, int]:
    found = not_found = failed = 0
    for target in targets(engine, limit):
        answer = ask(client, target)
        if answer is None:
            failed += 1
            continue
        record(engine, target, answer)
        if answer.get("cause"):
            found += 1
        else:
            not_found += 1
    return {"found": found, "not_found": not_found, "failed": failed}
