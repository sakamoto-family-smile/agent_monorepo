"""エージェントの内部 API からレポートを取り込む (PROPOSAL-0018 §4.1)。

本文は保存せず、採点と集計に要る値だけを `report_snapshots` に残す。
入力・出力のドリフト検査 (①②) は PR3 でここに足す。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, date, datetime
from typing import Any

import httpx
from sqlalchemy import insert, select
from sqlalchemy.engine import Engine

from llm_eval.calendar import add_business_days, market_for_ticker
from llm_eval.db import report_snapshots, state

log = logging.getLogger(__name__)

SINCE_KEY = "ingest:since_id"
PAGE_LIMIT = 200
DEFAULT_HORIZON = 21

# 決算発表の予定に触れているか (§4.6 の 4: 予見できた外乱を織り込んでいたか)
_EARNINGS_RE = re.compile(r"決算|業績発表|earnings", re.IGNORECASE)


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def snapshot_row(report: dict[str, Any]) -> dict[str, Any]:
    """内部 API の 1 件を `report_snapshots` の行にする。"""
    text = report.get("report_text") or ""
    base_date = _parse_date(report.get("base_date"))
    horizon = report.get("forecast_horizon_days") or DEFAULT_HORIZON
    end_date = _parse_date(report.get("forecast_end_date"))
    if end_date is None and base_date is not None:
        end_date = add_business_days(base_date, horizon, market_for_ticker(report["ticker"]))
    bands = report.get("forecast_bands")
    scorable = base_date is not None and report.get("base_close") and (report.get("stance") or bands)
    return {
        "report_id": report["id"],
        "ticker": report["ticker"],
        "company_name": report.get("company_name"),
        "created_at": report.get("created_at"),
        "run_kind": report.get("run_kind") or "user",
        "panel_version": report.get("panel_version"),
        "prompt_version": report.get("prompt_version"),
        "code_version": report.get("code_version"),
        "llm_model": report.get("llm_model"),
        "trace_id": report.get("trace_id"),
        "stance": report.get("stance"),
        "confidence": report.get("confidence"),
        "base_date": base_date,
        "base_close": report.get("base_close"),
        "horizon_days": horizon,
        "end_date": end_date,
        "bands": json.dumps(bands) if bands else None,
        "report_length": len(text),
        "earnings_mentioned": bool(_EARNINGS_RE.search(text)),
        "input_status": json.dumps(report["input_status"]) if report.get("input_status") else None,
        "ingested_at": datetime.now(UTC),
        "score_status": "pending" if scorable else "unscorable",
        "score_attempts": 0,
        "score_note": None if scorable else "判断・予測帯・基準日のどれかがない",
    }


def get_state(engine: Engine, key: str, default: str = "") -> str:
    with engine.connect() as conn:
        value = conn.scalar(select(state.c.value).where(state.c.key == key))
    return default if value is None else value


def set_state(engine: Engine, key: str, value: str) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        updated = conn.execute(
            state.update().where(state.c.key == key).values(value=value, updated_at=now)
        ).rowcount
        if not updated:
            conn.execute(insert(state).values(key=key, value=value, updated_at=now))


def ingest(engine: Engine, client: httpx.Client) -> int:
    """前回の続きから全件を取り込み、取り込んだ件数を返す。"""
    since_id = int(get_state(engine, SINCE_KEY, "0"))
    total = 0
    while True:
        resp = client.get("/internal/reports", params={"since_id": since_id, "limit": PAGE_LIMIT})
        resp.raise_for_status()
        body = resp.json()
        reports = body.get("reports") or []
        if not reports:
            break
        with engine.begin() as conn:
            known = set(
                conn.scalars(
                    select(report_snapshots.c.report_id).where(
                        report_snapshots.c.report_id.in_([r["id"] for r in reports])
                    )
                )
            )
            rows = [snapshot_row(r) for r in reports if r["id"] not in known]
            if rows:
                conn.execute(insert(report_snapshots), rows)
        total += len(rows)
        since_id = int(body["next_since_id"])
        set_state(engine, SINCE_KEY, str(since_id))
        if len(reports) < PAGE_LIMIT:
            break
    log.info("ingested %d reports (since_id=%d)", total, since_id)
    return total


def agent_client(base_url: str, token: str) -> httpx.Client:
    return httpx.Client(
        base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=30.0
    )
