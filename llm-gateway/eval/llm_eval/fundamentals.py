"""決算の数字の取り込みと、時価総額の計算に使う日足 (PROPOSAL-0020 PR3)。

    GET {AGENT_API_URL}/internal/fundamentals?since_id=…  → fundamentals

段 1 の版 2 (``s1-v2``) の過去の検証で、各月末の点数を、その日の前日までに提出された書類だけで計算する。
時価総額 = (発行済株式数 − 自己株式) × 提出日より後の株式分割の倍率 × 分割を今の基準で調整した終値。
調整後の終値 (``screen_bars``) は配当でも調整されて過去ほど低く出るので、時価総額には使わない。
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta

import httpx
import numpy as np
import pandas as pd
from sqlalchemy import delete, insert, select
from sqlalchemy.engine import Engine
from stock_factors.fetch import download_bars

from llm_eval.ingest import get_state, set_state
from llm_eval.screen_db import fundamentals, screen_split_bars

log = logging.getLogger(__name__)

SINCE_KEY = "fundamentals:since_id"
MAX_PAGES = 200
PAGE = 2000
CHUNK = 100
PAUSE_SEC = 2.0
COVERAGE_SLACK = timedelta(days=10)

_EPOCH = date(1970, 1, 1)

Fetch = Callable[..., tuple[pd.DataFrame, ...]]


def ingest_fundamentals(engine: Engine, client: httpx.Client) -> int:
    """エージェントの内部 API から、新しい決算の数字を取り込む。取り込んだ書類の数を返す。"""
    since = int(get_state(engine, SINCE_KEY, "0") or 0)
    n = 0
    for _ in range(MAX_PAGES):
        resp = client.get("/internal/fundamentals", params={"since_id": since, "limit": PAGE})
        resp.raise_for_status()
        body = resp.json()
        rows = body.get("fundamentals") or []
        if not rows:
            break
        with engine.begin() as conn:
            ids = [r["doc_id"] for r in rows]
            conn.execute(delete(fundamentals).where(fundamentals.c.doc_id.in_(ids)))
            conn.execute(
                insert(fundamentals),
                [
                    {
                        "doc_id": r["doc_id"],
                        "agent_id": r["id"],
                        "ticker": r["ticker"],
                        "doc_type": r["doc_type"],
                        "submit_date": date.fromisoformat(r["submit_date"]),
                        "period_end": date.fromisoformat(r["period_end"]) if r.get("period_end") else None,
                        "period_kind": r.get("period_kind"),
                        "status": r["status"],
                        "values": json.dumps(r["values"]) if r.get("values") is not None else None,
                    }
                    for r in rows
                ],
            )
        n += len(rows)
        since = int(body.get("next_since_id", since))
        set_state(engine, SINCE_KEY, str(since))
    return n


def load_filings(engine: Engine, tickers: Sequence[str] | None = None) -> pd.DataFrame:
    """読めた書類を、stock-factors の ``latest_filings`` に渡せる形で返す。"""
    q = select(fundamentals).where(fundamentals.c.status == "ok")
    if tickers is not None:
        q = q.where(fundamentals.c.ticker.in_(list(tickers)))
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(q)]
    records = [{**json.loads(r.pop("values") or "{}"), **r} for r in rows]
    return pd.DataFrame(records)


def _encode(close: pd.Series, splits: pd.Series) -> bytes:
    days = np.array([(ts.date() - _EPOCH).days for ts in close.index], dtype=np.int32)
    buf = io.BytesIO()
    np.savez_compressed(
        buf,
        d=days,
        c=close.to_numpy(dtype=np.float64),
        s=splits.reindex(close.index).fillna(0.0).to_numpy(dtype=np.float64),
    )
    return buf.getvalue()


def _decode(payload: bytes) -> tuple[pd.Series, pd.Series]:
    z = np.load(io.BytesIO(payload))
    idx = pd.to_datetime(z["d"].astype("int64"), unit="D")
    return pd.Series(z["c"], index=idx), pd.Series(z["s"], index=idx)


def _fetch_split_bars(tickers: Sequence[str], start: date, end: date, *, pause: float) -> tuple[pd.DataFrame, ...]:
    return download_bars(tickers, start, end, fields=("Close", "Stock Splits"), auto_adjust=False, pause=pause)


def load_split_bars(
    engine: Engine,
    tickers: Sequence[str],
    start: date,
    end: date,
    *,
    fetch: Fetch = _fetch_split_bars,
    chunk: int = CHUNK,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """分割だけを調整した終値と分割の倍率。保存になければ取って保存する (次は取り直さない)。"""
    tickers = list(dict.fromkeys(tickers))
    with engine.connect() as conn:
        saved = {
            r.ticker: r
            for r in conn.execute(
                select(
                    screen_split_bars.c.ticker, screen_split_bars.c.requested_start, screen_split_bars.c.requested_end
                ).where(screen_split_bars.c.ticker.in_(tickers))
            )
        }
    missing = [
        t
        for t in tickers
        if t not in saved
        or saved[t].requested_start > start + COVERAGE_SLACK
        or saved[t].requested_end < end - COVERAGE_SLACK
    ]
    log.info("split bars: %d saved, %d to fetch", len(tickers) - len(missing), len(missing))
    for i in range(0, len(missing), chunk):
        batch = missing[i : i + chunk]
        close, splits = fetch(batch, start, end, pause=PAUSE_SEC)
        now = datetime.now(UTC)
        rows = []
        for t in batch:
            c = close[t].dropna() if t in close.columns else pd.Series(dtype=float)
            s = splits[t] if t in splits.columns else pd.Series(dtype=float)
            rows.append(
                {
                    "ticker": t,
                    "payload": _encode(c, s) if len(c) else None,
                    "requested_start": start,
                    "requested_end": end,
                    "fetched_at": now,
                }
            )
        with engine.begin() as conn:
            conn.execute(delete(screen_split_bars).where(screen_split_bars.c.ticker.in_(batch)))
            conn.execute(insert(screen_split_bars), rows)
        log.info("split bars: fetched %d/%d", min(i + chunk, len(missing)), len(missing))
    closes: dict[str, pd.Series] = {}
    splits_out: dict[str, pd.Series] = {}
    with engine.connect() as conn:
        for r in conn.execute(
            select(screen_split_bars.c.ticker, screen_split_bars.c.payload).where(screen_split_bars.c.ticker.in_(tickers))
        ):
            if r.payload:
                closes[r.ticker], splits_out[r.ticker] = _decode(r.payload)
    close = pd.DataFrame(closes).sort_index()
    splits = pd.DataFrame(splits_out).reindex(index=close.index, columns=close.columns).fillna(0.0)
    return close, splits
