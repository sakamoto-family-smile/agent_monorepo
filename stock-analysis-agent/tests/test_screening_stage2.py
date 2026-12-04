"""多段の絞り込みの段 2 (PROPOSAL-0020 PR4): 候補と対照の選び方・答えの検査・順位と業種の上限・保存・内部 API。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import sqlalchemy as sa
from agents.screening import llm_screen
from agents.screening.llm_screen import (
    Stage2Answer,
    choose_candidates,
    parse_answer,
    rank_results,
)
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services.db_models import ScreenRun, ScreenScore

import config
from alembic import command

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t0k3n-for-tests"
SECTORS = ["情報・通信業", "電気機器", "輸送用機器", "銀行業", "小売業"]


def _stage1(n: int = 60, top: int = 20) -> list[dict]:
    """順位 1..n の段 1 の点数。上位 ``top`` に印。最後の 2 銘柄は点数なし。"""
    out = []
    for i in range(n):
        t = f"{1000 + i}.T"
        scored = i < n - 2
        out.append(
            {
                "ticker": t,
                "score": (1.0 - i / n) if scored else None,
                "rank": i + 1 if scored else None,
                "selected": i < top,
                "control": False,
                "sector33": SECTORS[i % len(SECTORS)],
                "factors": {"momentum_12_1": 0.1 * (n - i), "low_vol_60d": -0.2},
            }
        )
    return out


# --- 候補と対照 ---


def test_candidates_take_top_and_random_controls_from_unselected_reproducibly():
    stage1 = _stage1()
    a = choose_candidates(stage1, top=20, controls=8, max_total=120, seed="2026-11-27:1")
    b = choose_candidates(stage1, top=20, controls=8, max_total=120, seed="2026-11-27:1")
    c = choose_candidates(stage1, top=20, controls=8, max_total=120, seed="2026-12-04:2")
    assert [x["ticker"] for x in a] == [x["ticker"] for x in b]
    top = [x for x in a if not x["control"]]
    ctrl = [x for x in a if x["control"]]
    assert [x["rank"] for x in top] == list(range(1, 21))
    assert len(ctrl) == 8
    # 対照は選ばれなかった銘柄 (21 位以下) から。点数のない銘柄は入れない
    assert all(x["rank"] is not None and x["rank"] > 20 for x in ctrl)
    assert {x["ticker"] for x in ctrl} != {x["ticker"] for x in c if x["control"]}


def test_candidates_shrink_keeping_control_ratio_under_max():
    out = choose_candidates(_stage1(), top=20, controls=5, max_total=10, seed="s")
    assert len(out) == 10
    assert sum(x["control"] for x in out) == 2
    assert [x["rank"] for x in out if not x["control"]] == list(range(1, 9))


# --- 答えの検査 ---


def test_parse_answer_uses_last_object_with_score_even_if_nested():
    text = '例: {"score": 0} ではなく\n{"score": -1, "reason": "x", "risks": [], "extra": {"a": 1}}'
    assert parse_answer(text).score == -1.0


def test_parse_answer_accepts_json_and_trims():
    text = 'はい。\n{"score": 1.5, "reason": "  受注が\n伸びている  ", "risks": ["決算発表 12/10", "", 3, "a", "b", "c"]}'
    a = parse_answer(text)
    assert a.score == 1.5
    assert a.reason == "受注が 伸びている"
    assert a.risks == ["決算発表 12/10", "a", "b"]


@pytest.mark.parametrize(
    "text",
    [
        "点数は 1 です",
        '{"score": 3, "reason": "x"}',
        '{"score": "1", "reason": "x"}',
        '{"score": true}',
        '{"score": NaN}',
        '{"reason": "x"}',
        "[1, 2]",
    ],
)
def test_parse_answer_rejects_broken_or_out_of_range(text):
    assert parse_answer(text).score is None


# --- 順位と選び出し ---


def test_rank_results_caps_sector_and_never_selects_controls():
    cands = [
        {"ticker": f"{i}.T", "rank": i, "score": 1.0, "control": i > 8, "sector33": "電気機器" if i <= 5 else "銀行業", "factors": {"a": 1}}
        for i in range(1, 11)
    ]
    # 対照 (9, 10) にいちばん高い点数。電気機器 (1〜5) はどれも同じ点数で、段 1 の順位の高い 3 つだけ選ばれる
    answers = {f"{i}.T": Stage2Answer(2.0 if i > 8 else 1.0, "r", []) for i in range(1, 11)}
    out = {x["ticker"]: x for x in rank_results(cands, answers, top=5)}
    assert [t for t, x in out.items() if x["selected"]] == ["1.T", "2.T", "3.T", "6.T", "7.T"]
    assert out["9.T"]["rank"] == 1 and not out["9.T"]["selected"]
    assert out["1.T"]["rank"] == 3 and out["1.T"]["prev_rank"] == 1
    assert out["1.T"]["factors"] == {"a": 1, "stage1_score": 1.0}


def test_rank_results_keeps_unscored_candidates_without_rank():
    cands = [{"ticker": "a", "rank": 1, "score": 1.0, "control": False, "sector33": "x"}]
    out = rank_results(cands, {"a": Stage2Answer(None)}, top=10)
    assert out[0]["score"] is None and out[0]["rank"] is None and not out[0]["selected"]


def test_prompt_hides_stage1_rank_and_control_flag_and_includes_texts():
    cand = {"ticker": "7203.T", "rank": 3, "score": 0.9, "control": True, "sector33": "輸送用機器",
            "factors": {"momentum_12_1": 0.25, "earnings_yield": 0.08}}
    prompt = llm_screen.build_prompt(
        cand,
        name="トヨタ自動車",
        base_date="2026-11-27",
        filing={"doc_label": "有価証券報告書", "period_end": "2026-03-31", "submit_date": "2026-06-20", "net_sales": 4.5e13},
        texts={"business_risks": "為替の変動", "management_analysis": "増収増益"},
    )
    assert "トヨタ自動車" in prompt and "2026-11-27" in prompt
    assert "為替の変動" in prompt and "増収増益" in prompt and "450,000.0 億円" in prompt
    assert "対照" not in prompt and "順位" not in prompt


# --- 1 回分の実行 ---


@pytest.fixture
async def db(tmp_path: Path, monkeypatch):
    from services import database
    from services.db_engine import dispose_engine

    await dispose_engine()
    monkeypatch.setattr(config.settings, "database_url", "", raising=False)
    monkeypatch.setattr(config.settings, "db_host", "", raising=False)
    monkeypatch.setattr(config.settings, "db_path", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(config.settings, "db_auto_create", True, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage1_top", 20, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage2_controls", 6, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage2_max", 120, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage2_top", 5, raising=False)
    monkeypatch.setattr(config.settings, "edinet_api_key", "", raising=False)
    monkeypatch.setattr(config.settings, "llm_gateway_url", "", raising=False)
    await database.init_db()
    yield database
    await dispose_engine()


async def _seed_stage1(base_date: str = "2026-11-27") -> int:
    from services import screening_repo

    stage1 = _stage1()
    await screening_repo.save_universe(
        "2026-11",
        "2026-10-31",
        [
            {"ticker": s["ticker"], "code": s["ticker"][:4], "name": f"銘柄{s['ticker'][:4]}", "market": "プライム",
             "sector33": s["sector33"], "value_rank": i + 1}
            for i, s in enumerate(stage1)
        ],
    )
    return await screening_repo.save_run(
        stage=1, version="s1-v1", base_date=base_date, universe_version="2026-11", n_universe=len(stage1), scores=stage1
    )


def _fake_ask(prompts: list[str]):
    async def ask(prompt: str) -> str:
        prompts.append(prompt)
        code = int(prompt.split("（")[1][:4])
        return json.dumps({"score": round(((code * 7) % 9 - 4) / 2, 1), "reason": f"理由{code}", "risks": ["決算"]})

    return ask


async def test_stage2_scores_saves_and_skips_second_time(db):
    source = await _seed_stage1()
    prompts: list[str] = []
    out = await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask(prompts))
    assert out["source_run_id"] == source and out["candidates"] == 26 and out["controls"] == 6
    assert out["scored"] == 26 and len(out["selected"]) == 5 and len(prompts) == 26

    from services.db_engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        run = (await session.scalars(sa.select(ScreenRun).where(ScreenRun.stage == 2))).one()
        rows = (await session.scalars(sa.select(ScreenScore).where(ScreenScore.run_id == run.id))).all()
    assert (run.version, run.base_date, run.source_run_id, run.n_universe, run.model) == (
        "s2-v1", "2026-11-27", source, 26, "claude-haiku-5-5"
    )
    assert sum(r.control for r in rows) == 6 and sum(r.selected for r in rows) == 5
    assert all(r.prev_rank is not None and json.loads(r.risks) == ["決算"] for r in rows)

    again = await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask(prompts))
    assert again["skipped"] and len(prompts) == 26


async def test_stage2_skips_when_stage1_is_stale_or_missing(db):
    assert (await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask([])))["skipped"]
    await _seed_stage1("2026-11-13")
    out = await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask([]))
    assert out["skipped"] and out["reason"] == "段 1 の回が古い"


async def test_stage2_keeps_going_on_bad_answers_and_stops_after_repeated_errors(db, monkeypatch):
    await _seed_stage1()
    monkeypatch.setattr(config.settings, "screen_stage2_concurrency", 1, raising=False)
    calls = {"n": 0}

    async def flaky(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] <= 2:
            return '{"score": 1.0, "reason": "ok"}'
        if calls["n"] == 3:
            return "壊れた答え"
        raise RuntimeError("gateway down")

    out = await llm_screen.run_stage2(date(2026, 11, 28), ask=flaky)
    assert out["stopped"] and out["scored"] == 2
    assert out["failures"] == {"llm": 5, "texts": 0, "invalid": 1}


async def test_stage2_raises_when_nothing_could_be_scored(db):
    await _seed_stage1()

    async def broken(prompt: str) -> str:
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await llm_screen.run_stage2(date(2026, 11, 28), ask=broken)


async def test_stage2_reads_filings_and_annual_report_texts(db):
    from services import fundamentals_repo

    await _seed_stage1()
    await fundamentals_repo.save(
        [
            {"doc_id": "S100A", "ticker": "1000.T", "doc_type": "120", "submit_date": "2026-06-20",
             "period_end": "2026-03-31", "period_kind": "FY", "status": "ok", "values": {"net_sales": 1e10}},
            {"doc_id": "S100B", "ticker": "1000.T", "doc_type": "160", "submit_date": "2026-11-10",
             "period_end": "2026-09-30", "period_kind": "HY", "status": "ok", "values": {"net_sales": 6e9}},
            {"doc_id": "S100C", "ticker": "1000.T", "doc_type": "120", "submit_date": "2026-12-01",
             "period_end": "2026-09-30", "period_kind": "FY", "status": "ok", "values": {"net_sales": 2e10}},
        ]
    )
    read: list[str] = []

    async def read_texts(doc_id: str) -> dict[str, str]:
        read.append(doc_id)
        return {"business_risks": f"リスク{doc_id}"}

    prompts: list[str] = []
    await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask(prompts), read_texts=read_texts)
    # 基準日より後に出た書類 (S100C) は使わない。数字は直近の半期、文章は直近の有報
    assert read == ["S100A"]
    p = next(p for p in prompts if "1000.T" in p)
    assert "リスクS100A" in p and "半期報告書" in p and "60.0 億円" in p


async def test_internal_screens_api_returns_stage2_fields(db, monkeypatch):
    from routes.internal import router

    await _seed_stage1()
    await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask([]))
    monkeypatch.setattr(config.settings, "internal_api_token", TOKEN, raising=False)
    app = FastAPI()
    app.include_router(router)
    body = TestClient(app).get(
        "/internal/screens", params={"since_id": 1, "limit": 5}, headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()
    run = body["runs"][0]
    assert run["stage"] == 2 and run["source_run_id"] == 1 and run["model"] == "claude-haiku-5-5"
    s = next(x for x in run["scores"] if x["selected"])
    assert s["reason"].startswith("理由") and s["risks"] == ["決算"] and s["prev_rank"] >= 1
    assert "stage1_score" in s["factors"]


def test_migration_0009_matches_models_and_downgrades(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    monkeypatch.setattr(config.settings, "database_url", f"sqlite+aiosqlite:///{db}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(cfg, "0008_fundamentals")
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO screen_runs (stage, version, base_date, universe_version, n_universe, n_scored) "
                "VALUES (1, 's1-v1', '2026-11-27', '2026-11', 1, 1)"
            ))
            conn.execute(sa.text("INSERT INTO screen_scores (run_id, ticker, score) VALUES (1, '7203.T', 0.5)"))
        command.upgrade(cfg, "head")
        insp = sa.inspect(engine)
        assert {c["name"] for c in insp.get_columns("screen_runs")} == {c.name for c in ScreenRun.__table__.columns}
        assert {c["name"] for c in insp.get_columns("screen_scores")} == {c.name for c in ScreenScore.__table__.columns}
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT prev_rank, risks FROM screen_scores")).one() == (None, None)
        command.downgrade(cfg, "0008_fundamentals")
        cols = {c["name"] for c in sa.inspect(sa.create_engine(f"sqlite:///{db}")).get_columns("screen_scores")}
        assert "prev_rank" not in cols and "score" in cols
    finally:
        engine.dispose()


def test_latest_filing_rows_handles_empty():
    assert llm_screen.latest_filing_rows(pd.DataFrame(), "2026-11-27") == ({}, {})


async def test_ask_model_raises_on_error_result(monkeypatch, tmp_path):
    class TextBlock:
        text = "Failed to authenticate."

    class AssistantMessage:
        content = [TextBlock()]

    class ResultMessage:
        is_error = True
        subtype = "error_during_execution"
        total_cost_usd = 0
        usage = {}

    async def fake_query(prompt, options):
        assert options.allowed_tools == [] and options.max_turns == 1
        yield AssistantMessage()
        yield ResultMessage()

    import claude_agent_sdk

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    monkeypatch.setattr(config.settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(config.settings, "llm_gateway_url", "", raising=False)
    with pytest.raises(RuntimeError, match="失敗"):
        await llm_screen.ask_model("p")


def test_factor_labels_cover_stage1_factor_names():
    from stock_factors import FACTOR_NAMES_V2, SIZE

    assert set(llm_screen.FACTOR_LABELS) == {*FACTOR_NAMES_V2, SIZE}
