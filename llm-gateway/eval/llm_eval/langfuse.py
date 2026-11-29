"""採点結果を Langfuse のスコアとして元の分析に付ける (PROPOSAL-0018 §4.2)。

Langfuse v4 では、エージェントが gateway に送った `x-litellm-trace-id` が session ID になるので、
`sessionId` を指定してスコアを付ける。スコアの id は (レポート, 名前) から決めるので、送り直しても重複しない。
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.engine import Engine

from llm_eval.db import disturbances, outcomes, report_snapshots

log = logging.getLogger(__name__)

# マクロの予定はほぼ毎回あるので、組み合わせには入れない (§4.6)
DISTURBANCE_TAGS = ("market", "sector", "earnings", "fx", "corporate_action")


def score_payloads(snapshot: dict[str, Any], outcome: dict[str, Any], dist: dict[str, Any]) -> list[dict]:
    """1 件の採点結果から、Langfuse に送るスコアの一覧を作る。値のないものは送らない。"""
    session = snapshot["trace_id"]
    rid = snapshot["report_id"]
    excess = outcome["ret_abs"] - outcome["ret_bench"]

    def score(name: str, value: Any, data_type: str, comment: str | None = None) -> dict:
        body = {
            "id": f"llm-eval-{rid}-{name}",
            "sessionId": session,
            "name": name,
            "value": value,
            "dataType": data_type,
        }
        if comment:
            body["comment"] = comment
        return body

    out: list[dict] = []
    if outcome.get("hit_rel") is not None:
        out.append(score(
            "direction_topix", int(outcome["hit_rel"]), "BOOLEAN",
            f"判断={snapshot['stance']} 実績={outcome['actual_rel']} 超過={excess:+.2%} 幅=±{outcome['band_rel']:.2%}",
        ))
    if outcome.get("hit_abs") is not None:
        out.append(score(
            "direction_abs", int(outcome["hit_abs"]), "BOOLEAN",
            f"実績={outcome['actual_abs']} リターン={outcome['ret_abs']:+.2%}",
        ))
    for name in ("band_hit_80", "band_hit_50"):
        if outcome.get(name) is not None:
            out.append(score(name, int(outcome[name]), "BOOLEAN"))
    if outcome.get("brier_model") is not None:
        out.append(score("brier", outcome["brier_model"], "NUMERIC", f"ベースライン={outcome['brier_base']:.3f}"))
    if outcome.get("crps_model") is not None:
        out.append(score("crps", outcome["crps_model"], "NUMERIC", f"ランダムウォーク={outcome['crps_base']:.4f}"))
    # 外乱のタグの組み合わせ (例: "market+earnings")。外乱なしの分析だけで精度を見るときに使う
    tags = [t for t in DISTURBANCE_TAGS if dist.get(t)]
    out.append(score("disturbance", "+".join(tags) if tags else "none", "CATEGORICAL"))
    # 予測帯 (P10〜P90) を外れたときだけ、主な要因を付ける
    if dist.get("primary_cause"):
        out.append(score("miss_cause", dist["primary_cause"], "CATEGORICAL"))
    return out


def post_pending(engine: Engine, client: httpx.Client) -> int:
    """まだ送っていない採点結果を送る。送れた件数を返す。trace ID のない分析は送らずに済ませる。"""
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                report_snapshots,
                *[c for c in outcomes.c if c.name != "report_id"],
                *[c for c in disturbances.c if c.name != "report_id"],
            )
            .join(outcomes, outcomes.c.report_id == report_snapshots.c.report_id)
            .join(disturbances, disturbances.c.report_id == report_snapshots.c.report_id)
            .where(outcomes.c.langfuse_posted.is_(False))
        ).all()
    sent = 0
    for row in rows:
        m = dict(row._mapping)
        if m.get("trace_id"):
            try:
                for body in score_payloads(m, m, m):
                    client.post("/api/public/scores", json=body).raise_for_status()
            except httpx.HTTPError as exc:
                log.warning("langfuse score failed for report %s: %s", m["report_id"], exc)
                continue
            sent += 1
        with engine.begin() as conn:
            conn.execute(
                update(outcomes).where(outcomes.c.report_id == m["report_id"]).values(langfuse_posted=True)
            )
    return sent


def langfuse_client(host: str, public_key: str, secret_key: str) -> httpx.Client:
    return httpx.Client(base_url=host, auth=(public_key, secret_key), timeout=30.0)
