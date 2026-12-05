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
    source_run_id: int | None = None,
    model: str | None = None,
) -> int:
    """1 回分の点数を保存し、回の id を返す。段 2 は元の段 1 の回と、点数を付けたモデルも残す。"""
    sm = get_sessionmaker()
    async with sm() as session, session.begin():
        run = ScreenRun(
            stage=stage,
            version=version,
            base_date=base_date,
            universe_version=universe_version,
            n_universe=n_universe,
            n_scored=sum(1 for s in scores if s.get("score") is not None),
            source_run_id=source_run_id,
            model=model,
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
                prev_rank=s.get("prev_rank"),
                risks=json.dumps(s["risks"], ensure_ascii=False) if s.get("risks") else None,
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
                    "source_run_id": run.source_run_id,
                    "model": run.model,
                    "scores": [
                        {
                            "ticker": s.ticker,
                            "score": s.score,
                            "rank": s.rank,
                            "selected": bool(s.selected),
                            "control": bool(s.control),
                            "sector33": s.sector33,
                            "factors": json.loads(s.factors) if s.factors else None,
                            "prev_rank": s.prev_rank,
                            "reason": s.reason,
                            "risks": json.loads(s.risks) if s.risks else None,
                        }
                        for s in scores
                    ],
                }
            )
    return out


async def latest_run(stage: int) -> dict[str, Any] | None:
    """``stage`` のいちばん新しい基準日の回 (点数は含めない)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        run = await session.scalar(
            select(ScreenRun).where(ScreenRun.stage == stage).order_by(ScreenRun.base_date.desc(), ScreenRun.id.desc())
        )
    return _run_dict(run)


def _run_dict(run: ScreenRun | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "id": run.id,
        "stage": run.stage,
        "version": run.version,
        "base_date": run.base_date,
        "universe_version": run.universe_version,
        "n_universe": run.n_universe,
        "n_scored": run.n_scored,
        "source_run_id": run.source_run_id,
        "created_at": run.created_at,
    }


async def get_run(run_id: int) -> dict[str, Any] | None:
    """回の id から回 (点数は含めない)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        return _run_dict(await session.get(ScreenRun, run_id))


async def latest_run_between(stage: int, start: str, end: str) -> dict[str, Any] | None:
    """基準日が ``start`` 以上 ``end`` 以下の ``stage`` の回のうち、いちばん新しいもの (前週の回を探す用)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        run = await session.scalar(
            select(ScreenRun)
            .where(ScreenRun.stage == stage, ScreenRun.base_date >= start, ScreenRun.base_date <= end)
            .order_by(ScreenRun.base_date.desc(), ScreenRun.id.desc())
        )
    return _run_dict(run)


async def runs_from_source(stage: int, source_run_id: int) -> bool:
    """``source_run_id`` の回から作った ``stage`` の回がもうあるか。"""
    sm = get_sessionmaker()
    async with sm() as session:
        n = await session.scalar(
            select(func.count())
            .select_from(ScreenRun)
            .where(ScreenRun.stage == stage, ScreenRun.source_run_id == source_run_id)
        )
    return bool(n)


async def load_scores(run_id: int) -> list[dict[str, Any]]:
    """1 回分の銘柄ごとの点数 (順位の高い順。点数なしは最後)。"""
    sm = get_sessionmaker()
    async with sm() as session:
        rows = (await session.scalars(select(ScreenScore).where(ScreenScore.run_id == run_id))).all()
    out = [
        {
            "ticker": r.ticker,
            "score": r.score,
            "rank": r.rank,
            "selected": bool(r.selected),
            "control": bool(r.control),
            "sector33": r.sector33,
            "factors": json.loads(r.factors) if r.factors else None,
            "reason": r.reason,
            "prev_rank": r.prev_rank,
        }
        for r in rows
    ]
    return sorted(out, key=lambda x: (x["rank"] is None, x["rank"] or 0, x["ticker"]))
