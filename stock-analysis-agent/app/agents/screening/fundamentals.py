"""段 1 の決算の因子に使う数字を、EDINET の書類から取って提出日付きで保存する (PROPOSAL-0020 PR3)。

毎晩 (EDINET の書類一覧の日次処理の後) に次の 2 つを流す。

1. 書類一覧のさかのぼり: ``FUNDAMENTALS_FROM`` の日まで、1 回に ``FUNDAMENTALS_INDEX_DAYS`` 日ずつ
   過去の書類一覧を取り、有報・四半期・半期報告書だけを ``edinet_documents`` に足す。
   取り終えた日は ``edinet_index_days`` に残し、次はその続きから取る。
2. 決算の数字: ユニバースの銘柄の、まだ読んでいない書類を新しい順に ``FUNDAMENTALS_MAX_DOCS`` 通まで、
   XBRL を CSV にした zip (API の type=5) で取り、数字を ``fundamentals`` に保存する。
   zip は edinet-client の cache に置くので、2 回目からは取り直さない。

読むのは 有価証券報告書 (120)・半期報告書 (160)・第 2 四半期報告書 (140 のうち件名に「第2四半期」)。
2024 年 4 月から第 1・第 3 四半期報告書はなくなったので、前後で同じ書類の組み合わせになるように、
それより前も第 1・第 3 四半期は使わない。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from edinet_client import EdinetClient, parse_financials_csv

import config
from services import fundamentals_repo
from services.edinet_index_repo import EdinetIndexRepo

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
DOC_TYPES = ("120", "140", "160")
# FUNDAMENTALS_FROM が空なら、毎日の点数に要る分 (直近の有報と半期) だけさかのぼる
DEFAULT_LOOKBACK_DAYS = 550
# 続けてこれだけ取得に失敗したら、その回は止める (EDINET の障害や鍵の誤りで延々と待たないため)
MAX_CONSECUTIVE_ERRORS = 5
VALUE_FIELDS = (
    "net_sales",
    "operating_profit",
    "ordinary_profit",
    "net_profit",
    "prior_net_sales",
    "prior_operating_profit",
    "prior_ordinary_profit",
    "prior_net_profit",
    "prior_year_net_sales",
    "prior_year_operating_profit",
    "prior_year_ordinary_profit",
    "prior_year_net_profit",
    "equity",
    "total_assets",
    "shares_issued",
    "treasury_shares",
)

ClientFactory = Callable[[], EdinetClient]


def _default_client() -> EdinetClient:
    from agents.edinet_collector import _build_cache

    if not config.settings.edinet_api_key:
        raise RuntimeError("EDINET_API_KEY がないため、決算の数字を取れません")
    return EdinetClient(
        api_key=config.settings.edinet_api_key,
        cache=_build_cache(),
        min_interval_sec=config.settings.edinet_min_interval_sec,
    )


def days_to_scan(scanned: set[str], start: date, end: date, limit: int) -> list[date]:
    """``end`` から ``start`` へさかのぼって、まだ取っていない平日を ``limit`` 日まで。"""
    out: list[date] = []
    d = end
    while d >= start and len(out) < limit:
        if d.weekday() < 5 and d.isoformat() not in scanned:
            out.append(d)
        d -= timedelta(days=1)
    return out


async def scan_index(client: EdinetClient, days: Sequence[date]) -> dict[str, int]:
    """``days`` の書類一覧を取り、対象の書類だけを ``edinet_documents`` に足す。"""
    repo = EdinetIndexRepo()
    out = {"days": 0, "documents": 0, "failed_days": 0}
    for d in days:
        try:
            docs = await client.list_documents(d)
        except Exception:  # noqa: BLE001 - 1 日の失敗で全体を止めない (次の回に取り直す)
            logger.exception("EDINET の書類一覧を取れませんでした: %s", d)
            out["failed_days"] += 1
            continue
        targets = [m for m in docs if m.document_type in DOC_TYPES and m.securities_code]
        if targets:
            await repo.upsert_many(targets)
        await fundamentals_repo.mark_scanned(d.isoformat(), len(targets))
        out["days"] += 1
        out["documents"] += len(targets)
    return out


def _values(parsed: Any) -> dict[str, float | None]:
    return {name: getattr(parsed, name) for name in VALUE_FIELDS}


async def read_documents(client: EdinetClient, docs: Sequence[dict[str, Any]]) -> dict[str, int]:
    """書類の CSV を取って読み、``fundamentals`` に保存する。読めなかった書類も印を付けて残す。"""
    out = {"ok": 0, "empty": 0, "error": 0}
    errors = 0
    for doc in docs:
        try:
            body = await client.download(doc["document_id"], content_type="csv_zip")
        except Exception:  # noqa: BLE001 - 取得の失敗は次の回に取り直す (保存しない)
            logger.exception("EDINET の CSV を取れませんでした: %s", doc["document_id"])
            out["error"] += 1
            errors += 1
            if errors >= MAX_CONSECUTIVE_ERRORS:
                logger.warning("EDINET の取得の失敗が %d 回続いたので、この回は止めます", errors)
                break
            continue
        errors = 0
        parsed = await asyncio.to_thread(parse_financials_csv, body.bytes_payload, document_id=doc["document_id"])
        status = "ok" if parsed.has_data else "empty"
        out[status] += 1
        await fundamentals_repo.save(
            [
                {
                    "doc_id": doc["document_id"],
                    "ticker": fundamentals_repo.ticker_of(doc["securities_code"]),
                    "doc_type": doc["document_type"],
                    "submit_date": doc["submit_date"],
                    "period_end": (parsed.period_end.isoformat() if parsed.period_end else doc.get("period_end")),
                    "period_kind": parsed.period_kind if parsed.period_kind != "other" else None,
                    "status": status,
                    "values": _values(parsed) if parsed.has_data else None,
                }
            ]
        )
    return out


async def sync_fundamentals(
    tickers: Sequence[str],
    *,
    today: date,
    since: date,
    index_days: int,
    max_docs: int,
    client_factory: ClientFactory | None = None,
) -> dict[str, Any]:
    """書類一覧を ``since`` までさかのぼって取り、``tickers`` の決算の数字を読む。結果の要約を返す。"""
    codes = {fundamentals_repo.code_of(t) for t in tickers}
    async with (client_factory or _default_client)() as client:
        days = days_to_scan(await fundamentals_repo.scanned_days(), since, today - timedelta(days=1), index_days)
        index = await scan_index(client, days)
        docs = await fundamentals_repo.pending_documents(codes, since.isoformat(), limit=max_docs)
        read = await read_documents(client, docs)
    result = {"index": index, "read": read}
    logger.info("fundamentals: %s", result)
    return result


async def run_nightly(today: date | None = None, *, client_factory: ClientFactory | None = None) -> dict[str, Any]:
    """毎晩の処理: 今月のユニバース (なければ直近のもの) の銘柄の決算の数字を読む。"""
    from services import screening_repo

    today = today or datetime.now(JST).date()
    members = await screening_repo.load_universe(f"{today:%Y-%m}") or await screening_repo.load_latest_universe()
    if not members:
        logger.info("fundamentals: ユニバースがまだないので、何もしません")
        return {"skipped": True}
    s = config.settings
    since = date.fromisoformat(s.fundamentals_from) if s.fundamentals_from else today - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    return await sync_fundamentals(
        [m["ticker"] for m in members],
        today=today,
        since=since,
        index_days=s.fundamentals_index_days,
        max_docs=s.fundamentals_max_docs,
        client_factory=client_factory,
    )
