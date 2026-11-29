"""採点結果を Langfuse のスコアとして元の分析に付ける (PROPOSAL-0018 §4.2)。

Langfuse v4 では、エージェントが gateway に送った `x-litellm-trace-id` が session ID になるので、
`sessionId` を指定してスコアを付ける。スコアの id は (レポート, 名前) から決めるので、送り直しても重複しない。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import insert, select, update
from sqlalchemy.engine import Engine

from llm_eval.db import annotations, disturbances, outcomes, report_snapshots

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


QUEUE_DESCRIPTION = "llm-eval が入れる: 予測帯を外れた分析と、取り込みの検査で問題のあった分析 (PROPOSAL-0018)"
# 人が見て付ける外れの原因。Annotation Queue は評価の項目を 1 つ以上持たないと作れない
REVIEW_CONFIG = {
    "name": "review_cause",
    "dataType": "CATEGORICAL",
    "categories": [
        {"label": "モデルの誤り", "value": 0},
        {"label": "外乱（予見できない）", "value": 1},
        {"label": "データの誤り", "value": 2},
        {"label": "問題なし", "value": 3},
    ],
    "description": "Annotation Queue で付ける、外れ・検査の問題の原因 (PROPOSAL-0018)",
}


def _find_by_name(client: httpx.Client, path: str, name: str) -> str | None:
    page = 1
    while True:
        resp = client.get(path, params={"page": page, "limit": 50})
        resp.raise_for_status()
        body = resp.json()
        for item in body.get("data") or []:
            if item.get("name") == name and not item.get("isArchived"):
                return item["id"]
        if page >= int((body.get("meta") or {}).get("totalPages") or 1):
            return None
        page += 1


def ensure_queue(client: httpx.Client, name: str) -> str | None:
    """名前で Annotation Queue を探し、なければ評価の項目 (review_cause) と一緒に作る。使えなければ None。"""
    try:
        queue_id = _find_by_name(client, "/api/public/annotation-queues", name)
        if queue_id:
            return queue_id
        config_id = _find_by_name(client, "/api/public/score-configs", REVIEW_CONFIG["name"])
        if config_id is None:
            resp = client.post("/api/public/score-configs", json=REVIEW_CONFIG)
            resp.raise_for_status()
            config_id = resp.json()["id"]
        resp = client.post(
            "/api/public/annotation-queues",
            json={"name": name, "description": QUEUE_DESCRIPTION, "scoreConfigIds": [config_id]},
        )
        resp.raise_for_status()
        return resp.json()["id"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        log.warning("annotation queue unavailable: %s", exc)
        return None


def queue_enqueuer(engine: Engine, client: httpx.Client, queue_id: str):
    """レポートを Annotation Queue に入れる関数を返す。同じレポートは 1 度だけ入れる。"""

    def enqueue(report: dict[str, Any], reason: str) -> bool:
        report_id, session_id = report["report_id"], report.get("trace_id")
        if not session_id:
            return False
        with engine.connect() as conn:
            if conn.scalar(select(annotations.c.report_id).where(annotations.c.report_id == report_id)):
                return False
        try:
            client.post(
                f"/api/public/annotation-queues/{queue_id}/items",
                json={"objectId": session_id, "objectType": "SESSION", "status": "PENDING"},
            ).raise_for_status()
        except httpx.HTTPError as exc:
            log.warning("annotation queue item failed for report %s: %s", report_id, exc)
            return False
        with engine.begin() as conn:
            conn.execute(
                insert(annotations).values(report_id=report_id, reason=reason[:200], queued_at=datetime.now(UTC))
            )
        return True

    return enqueue


def langfuse_client(host: str, public_key: str, secret_key: str) -> httpx.Client:
    return httpx.Client(base_url=host, auth=(public_key, secret_key), timeout=30.0)
