"""多段の絞り込みのテーブル (`universe_members` / `screen_runs` / `screen_scores`) の読み書き (PROPOSAL-0020)。"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import delete, func, select

from services.db_engine import get_sessionmaker
from services.db_models import ScreenRun, ScreenScore, UniverseMember

# 内部 API で 1 回に返す回の数の上限 (1 回に約 1000 銘柄ある)
MAX_RUNS_PER_PAGE = 5


async def load_universe(version: str) -> list[dict[str, Any]]:
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (
            await session.scalars(
                select(UniverseMember)
                .where(UniverseMember.version == version)
                .order_by(UniverseMember.value_rank)
            )
        ).all()
    return [
        {
            "ticker": r.ticker,
            "code": r.code,
            "name": r.name,
            "market": r.market,
            "sector33": r.sector33,
            "sector17": r.sector17,
            "avg_trading_value": r.avg_trading_value,
            "value_rank": r.value_rank,
        }
        for r in rows
    ]


async def load_latest_universe() -> list[dict[str, Any]]:
    """いちばん新しい版のユニバース (今月の分がまだないとき用)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        latest = await session.scalar(select(func.max(UniverseMember.version)))
    return await load_universe(latest) if latest else []


async def save_universe(version: str, listed_as_of: str | None, members: list[dict[str, Any]]) -> None:
    """``version`` のユニバースを置き換える。"""
    sm = get_sessionmaker()
    async with sm() as session, session.begin():
        await session.execute(delete(UniverseMember).where(UniverseMember.version == version))
        session.add_all(
            UniverseMember(
                version=version,
                ticker=m["ticker"],
                code=m["code"],
                name=m.get("name"),
                market=m["market"],
                sector33=m.get("sector33"),
                sector17=m.get("sector17"),
                avg_trading_value=m.get("avg_trading_value"),
                value_rank=m["value_rank"],
                listed_as_of=listed_as_of,
            )
            for m in members
        )


async def run_exists(stage: int, version: str, base_date: str) -> bool:
    sm = get_sessionmaker()
    async with sm() as session:
        n = await session.scalar(
            select(func.count())
            .select_from(ScreenRun)
            .where(ScreenRun.stage == stage, ScreenRun.version == version, ScreenRun.base_date == base_date)
        )
    return bool(n)


async def save_run(
    *,
    stage: int,
    version: str,
    base_date: str,
    universe_version: str,
    n_universe: int,
    scores: list[dict[str, Any]],
) -> int:
    """1 回分の点数を保存し、回の id を返す。"""
    sm = get_sessionmaker()
    async with sm() as session, session.begin():
        run = ScreenRun(
            stage=stage,
            version=version,
            base_date=base_date,
            universe_version=universe_version,
            n_universe=n_universe,
            n_scored=sum(1 for s in scores if s.get("score") is not None),
        )
        session.add(run)
        await session.flush()
        session.add_all(
            ScreenScore(
                run_id=run.id,
                ticker=s["ticker"],
                score=s.get("score"),
                rank=s.get("rank"),
                selected=int(bool(s.get("selected"))),
                control=int(bool(s.get("control"))),
                sector33=s.get("sector33"),
                factors=json.dumps(s["factors"]) if s.get("factors") is not None else None,
                reason=s.get("reason"),
            )
            for s in scores
        )
        return run.id


async def list_runs_for_eval(since_id: int = 0, limit: int = MAX_RUNS_PER_PAGE) -> list[dict[str, Any]]:
    """id が ``since_id`` より大きい回を古い順に、銘柄ごとの点数つきで返す。"""
    sm = get_sessionmaker()
    async with sm() as session:
        runs = (
            await session.scalars(
                select(ScreenRun).where(ScreenRun.id > since_id).order_by(ScreenRun.id).limit(limit)
            )
        ).all()
        out: list[dict[str, Any]] = []
        for run in runs:
            scores = (
                await session.scalars(
                    select(ScreenScore).where(ScreenScore.run_id == run.id).order_by(ScreenScore.ticker)
                )
            ).all()
            out.append(
                {
                    "id": run.id,
                    "stage": run.stage,
                    "version": run.version,
                    "base_date": run.base_date,
                    "universe_version": run.universe_version,
                    "n_universe": run.n_universe,
                    "n_scored": run.n_scored,
                    "created_at": run.created_at,
                    "scores": [
                        {
                            "ticker": s.ticker,
                            "score": s.score,
                            "rank": s.rank,
                            "selected": bool(s.selected),
                            "control": bool(s.control),
                            "sector33": s.sector33,
                            "factors": json.loads(s.factors) if s.factors else None,
                        }
                        for s in scores
                    ],
                }
            )
    return out
