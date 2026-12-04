"""決算の数字 (`fundamentals`) と、書類一覧を取り終えた日 (`edinet_index_days`) の読み書き (PROPOSAL-0020 PR3)。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import pandas as pd
from sqlalchemy import and_, func, or_, select

from services.db_engine import get_sessionmaker
from services.db_models import EdinetDocument, EdinetIndexDay, Fundamental

# 第 1・第 3 四半期報告書は使わない (2024 年 4 月からなくなったので、前後で同じ組み合わせにする)
Q2_MARK = "第2四半期"
# 内部 API で 1 回に返す行数の上限
MAX_ROWS_PER_PAGE = 2000


def code_of(ticker: str) -> str:
    """``7203.T`` → ``7203``。"""
    return ticker.removesuffix(".T")


def ticker_of(securities_code: str) -> str:
    """EDINET の証券コード (5 桁、末尾はチェック用の 0) → ``7203.T``。"""
    return f"{securities_code[:4]}.T"


async def scanned_days() -> set[str]:
    sm = get_sessionmaker()
    async with sm() as session:
        return set((await session.scalars(select(EdinetIndexDay.day))).all())


async def mark_scanned(day: str, n_docs: int) -> None:
    sm = get_sessionmaker()
    async with sm() as session, session.begin():
        await session.merge(EdinetIndexDay(day=day, n_docs=n_docs))


async def pending_documents(codes: Iterable[str], since: str, limit: int) -> list[dict[str, Any]]:
    """``codes`` の銘柄の、まだ読んでいない有報・半期・第 2 四半期報告書 (新しい順)。取下げ・開示停止は除く。"""
    codes = sorted(set(codes))
    if not codes or limit <= 0:
        return []
    done = select(Fundamental.doc_id)
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.execute(
                select(
                    EdinetDocument.document_id,
                    EdinetDocument.securities_code,
                    EdinetDocument.document_type,
                    EdinetDocument.submit_date,
                    EdinetDocument.period_end,
                    EdinetDocument.description,
                )
                .where(
                    or_(
                        EdinetDocument.document_type.in_(["120", "160"]),
                        and_(EdinetDocument.document_type == "140", EdinetDocument.description.contains(Q2_MARK)),
                    ),
                    func.substr(EdinetDocument.securities_code, 1, 4).in_(codes),
                    EdinetDocument.submit_date >= since,
                    EdinetDocument.withdrawal_status == 0,
                    EdinetDocument.disclosure_status == 0,
                    EdinetDocument.document_id.not_in(done),
                )
                .order_by(EdinetDocument.submit_date.desc(), EdinetDocument.document_id)
                .limit(limit)
            )
        ).all()
    return [dict(r._mapping) for r in rows]


async def save(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    sm = get_sessionmaker()
    async with sm() as session, session.begin():
        session.add_all(
            Fundamental(
                doc_id=r["doc_id"],
                ticker=r["ticker"],
                doc_type=r["doc_type"],
                submit_date=r["submit_date"],
                period_end=r.get("period_end"),
                period_kind=r.get("period_kind"),
                status=r["status"],
                values=json.dumps(r["values"], ensure_ascii=False) if r.get("values") is not None else None,
            )
            for r in rows
        )


def _row_dict(r: Fundamental) -> dict[str, Any]:
    return {
        "id": r.id,
        "doc_id": r.doc_id,
        "ticker": r.ticker,
        "doc_type": r.doc_type,
        "submit_date": r.submit_date,
        "period_end": r.period_end,
        "period_kind": r.period_kind,
        "status": r.status,
        "values": json.loads(r.values) if r.values else None,
    }


async def load_filings(tickers: Iterable[str]) -> pd.DataFrame:
    """``tickers`` の読めた書類を、stock-factors の ``latest_filings`` に渡せる形で返す。"""
    tickers = sorted(set(tickers))
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(Fundamental).where(Fundamental.ticker.in_(tickers), Fundamental.status == "ok")
            )
        ).all()
    records = []
    for r in rows:
        d = _row_dict(r)
        records.append({**(d.pop("values") or {}), **d})
    return pd.DataFrame(records)


async def list_for_eval(since_id: int = 0, limit: int = MAX_ROWS_PER_PAGE) -> list[dict[str, Any]]:
    limit = max(1, min(limit, MAX_ROWS_PER_PAGE))
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(Fundamental).where(Fundamental.id > since_id).order_by(Fundamental.id).limit(limit)
            )
        ).all()
    return [_row_dict(r) for r in rows]


async def count_by_status() -> dict[str, int]:
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (await session.execute(select(Fundamental.status, func.count()).group_by(Fundamental.status))).all()
    return {status: n for status, n in rows}
