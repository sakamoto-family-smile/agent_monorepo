"""多段の絞り込みの段 3 (PROPOSAL-0020 PR5): 候補と対照・判断の点数・候補の順位付け (B3)・1 回分の実行と再試行。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
import sqlalchemy as sa
from agents.screening import stage3
from agents.screening.stage3 import (
    build_rank_prompt,
    choose_candidates,
    parse_ranking,
    stance_score,
)
from services.db_models import Report, ScreenRun, ScreenScore

import config
from tests.test_screening_stage2 import _fake_ask, _seed_stage1


def _stage2(n: int = 30, top: int = 10, controls: int = 6) -> list[dict]:
    """段 2 の回の点数。上位 ``top`` に印、最後の ``controls`` は段 2 の対照、1 銘柄は点数なし。"""
    out = []
    for i in range(n):
        ctrl = i >= n - controls
        scored = i != n - controls - 1
        out.append(
            {
                "ticker": f"{2000 + i}.T",
                "score": (2.0 - i / 10) if scored else None,
                "rank": i + 1 if scored else None,
                "selected": i < top,
                "control": ctrl,
                "sector33": "電気機器",
                "factors": {"stage1_score": 1.0 - i / 100},
            }
        )
    return out


# --- 候補と対照 ---


def test_candidates_take_stage2_top_and_controls_from_mid_low_ranks_reproducibly():
    s2 = _stage2()
    a = choose_candidates(s2, top=10, controls=5, max_total=15, seed="2026-11-27:2")
    b = choose_candidates(s2, top=10, controls=5, max_total=15, seed="2026-11-27:2")
    c = choose_candidates(s2, top=10, controls=5, max_total=15, seed="2026-12-04:9")
    assert [x["ticker"] for x in a] == [x["ticker"] for x in b]
    top = [x for x in a if not x["control"]]
    ctrl = [x for x in a if x["control"]]
    assert [x["rank"] for x in top] == list(range(1, 11))
    assert len(ctrl) == 5
    # 対照は段 2 で選ばれなかった段 1 の上位から (段 2 の対照・点数なしは入れない)
    stage2_controls = {x["ticker"] for x in s2 if x["control"]}
    assert all(x["rank"] > 10 and x["ticker"] not in stage2_controls for x in ctrl)
    assert {x["ticker"] for x in ctrl} != {x["ticker"] for x in c if x["control"]}


def test_candidates_shrink_keeping_control_ratio_under_max():
    out = choose_candidates(_stage2(), top=10, controls=5, max_total=6, seed="s")
    assert len(out) == 6 and sum(x["control"] for x in out) == 2


# --- 判断の点数 ---


@pytest.mark.parametrize(
    ("stance", "confidence", "expected"),
    [
        ("bullish", "high", 1.0),
        ("bullish", "low", pytest.approx(1 / 3)),
        ("bullish", None, pytest.approx(2 / 3)),
        ("neutral", "high", 0.0),
        ("bearish", "medium", pytest.approx(-2 / 3)),
        (None, "high", None),
        ("unknown", "high", None),
    ],
)
def test_stance_score(stance, confidence, expected):
    assert stance_score(stance, confidence) == expected


# --- 候補の順位付け (B3) ---


def _items() -> list[dict]:
    return [
        {"ticker": f"{3000 + i}.T", "name": f"銘柄{i}", "control": i >= 3, "prev_rank": i + 1, "excerpt": f"要約{i}"}
        for i in range(5)
    ]


def test_rank_prompt_hides_control_and_stage2_rank_and_shuffles_reproducibly():
    items = _items()
    p1 = build_rank_prompt(items, base_date="2026-11-27", seed="x")
    p2 = build_rank_prompt(items, base_date="2026-11-27", seed="x")
    assert p1 == p2
    assert all(f"要約{i}" in p1 for i in range(5)) and "2026-11-27" in p1
    assert "対照" not in p1 and "順位" not in p1.split("## 依頼")[0]
    order = [p1.index(f"{3000 + i}.T") for i in range(5)]
    assert order != sorted(order) or build_rank_prompt(items, base_date="2026-11-27", seed="y") != p1


def test_parse_ranking_accepts_a_full_permutation_only():
    tickers = ["1.T", "2.T", "3.T"]
    assert parse_ranking('はい\n{"order": ["2.T", "3.T", "1.T"]}', tickers) == ["2.T", "3.T", "1.T"]
    assert parse_ranking('{"order": ["2.T", "2.T", "1.T"]}', tickers) is None
    assert parse_ranking('{"order": ["2.T", "1.T"]}', tickers) is None
    assert parse_ranking('{"order": ["2.T", "1.T", "9.T"]}', tickers) is None
    assert parse_ranking("順位は 2, 3, 1", tickers) is None


# --- 1 回分の実行 ---


@pytest.fixture
async def db(tmp_path: Path, monkeypatch):
    from services import database
    from services.analysis_limiter import reset_analysis_slots
    from services.db_engine import dispose_engine

    await dispose_engine()
    reset_analysis_slots()
    monkeypatch.setattr(config.settings, "database_url", "", raising=False)
    monkeypatch.setattr(config.settings, "db_host", "", raising=False)
    monkeypatch.setattr(config.settings, "db_path", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(config.settings, "db_auto_create", True, raising=False)
    monkeypatch.setattr(config.settings, "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(config.settings, "panel_snapshot_dir", str(tmp_path / "panel"), raising=False)
    monkeypatch.setattr(config.settings, "screen_stage1_top", 20, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage2_controls", 6, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage2_max", 120, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage2_top", 5, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage3_top", 5, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage3_controls", 3, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage3_max", 15, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage3_rank_enabled", True, raising=False)
    monkeypatch.setattr(config.settings, "edinet_api_key", "", raising=False)
    monkeypatch.setattr(config.settings, "llm_gateway_url", "", raising=False)
    await database.init_db()
    yield database
    await dispose_engine()


async def _seed_stage2() -> int:
    from agents.screening import llm_screen

    await _seed_stage1()
    out = await llm_screen.run_stage2(date(2026, 11, 28), ask=_fake_ask([]))
    return out["run_id"]


STANCES = ["bullish", "neutral", "bearish"]


def _fake_runner(calls: list, fail: set[str] | None = None):
    """分析の代わりに、判断つきのレポートを保存して report_complete を返す。"""
    from services.database import ReportEvaluation, save_report

    async def runner(request, context):
        calls.append((request.query, context.run_kind, context.panel_version, context.gateway_key))
        if fail and request.query in fail:
            raise RuntimeError("analysis failed")
        code = int(request.query[:4])
        rid = await save_report(
            request.query,
            context.company_name,
            {"report_text": f"# {request.query} の要約\n本文{code}\n総合判断: 強気 / 確信度: 高"},
            ReportEvaluation(
                stance=STANCES[code % 3], confidence="high", run_kind=context.run_kind,
                panel_version=context.panel_version,
            ),
        )
        yield {"type": "report_complete", "report_id": rid}

    return runner


def _fake_rank(prompts: list[str]):
    async def ask(prompt: str) -> str:
        prompts.append(prompt)
        tickers = sorted({line.split("（")[1].split("）")[0] for line in prompt.splitlines() if line.startswith("### ")})
        return json.dumps({"order": tickers[::-1]})

    return ask


async def _stage3_rows():
    from services.db_engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        run = (await session.scalars(sa.select(ScreenRun).where(ScreenRun.stage == 3))).one()
        rows = (await session.scalars(sa.select(ScreenScore).where(ScreenScore.run_id == run.id))).all()
        reports = (await session.scalars(sa.select(Report))).all()
    return run, {r.ticker: r for r in rows}, reports


async def test_stage3_analyses_ranks_saves_and_skips_second_time(db):
    source = await _seed_stage2()
    calls: list = []
    prompts: list[str] = []
    out = await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner(calls), ask=_fake_rank(prompts))
    assert out["source_run_id"] == source and out["analyzed"] == 8 and out["ranked"] is True
    kinds = [c[1] for c in calls]
    assert kinds.count("funnel") == 5 and kinds.count("funnel_control") == 3
    assert {c[2] for c in calls} == {f"s3-v1:{source}"}
    assert len(prompts) == 1 and "対照" not in prompts[0]

    run, rows, reports = await _stage3_rows()
    assert (run.version, run.base_date, run.source_run_id, run.n_universe) == ("s3-v1", "2026-11-27", source, 8)
    assert sum(r.selected for r in rows.values()) == 5 and sum(r.control for r in rows.values()) == 3
    assert not any(r.selected and r.control for r in rows.values())
    for t, r in rows.items():
        expected = {"bullish": 1.0, "neutral": 0.0, "bearish": -1.0}[STANCES[int(t[:4]) % 3]]
        f = json.loads(r.factors)
        assert r.score == expected and r.prev_rank is not None
        assert set(f) == {"stage2_score", "b3_score", "report_id"}
        assert 0.0 <= f["b3_score"] <= 1.0
    # B3 は銘柄コードの逆順で答えたので、コードのいちばん大きい銘柄が 1 位
    best = max(rows, key=lambda t: int(t[:4]))
    assert rows[best].rank == 1 and json.loads(rows[best].factors)["b3_score"] == 1.0
    assert all(r.run_kind in ("funnel", "funnel_control") for r in reports)

    again = await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner(calls), ask=_fake_rank(prompts))
    assert again["skipped"] and len(calls) == 8


async def test_stage3_retries_only_failed_analyses_before_saving(db):
    await _seed_stage2()
    calls: list = []
    state = {"failed": None}
    inner = _fake_runner(calls)

    async def fail_second(request, context):
        # 2 件目だけ失敗させる (1 件目が終わってから)
        if len(calls) == 1 and state["failed"] is None:
            state["failed"] = request.query
            raise RuntimeError("analysis failed")
        async for event in inner(request, context):
            yield event

    with pytest.raises(RuntimeError, match="1 銘柄"):
        await stage3.run_stage3(date(2026, 11, 28), runner=fail_second, ask=_fake_rank([]))
    assert len(calls) == 7
    from services.db_engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        assert (await session.scalar(sa.select(sa.func.count()).select_from(ScreenRun).where(ScreenRun.stage == 3))) == 0
    retry: list = []
    out = await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner(retry), ask=_fake_rank([]))
    assert [c[0] for c in retry] == [state["failed"]] and out["analyzed"] == 8
    _, rows, reports = await _stage3_rows()
    assert len(rows) == 8 and len(reports) == 8


async def test_stage3_stops_after_repeated_failures(db):
    await _seed_stage2()
    calls: list = []

    async def broken(request, context):
        calls.append(request.query)
        raise RuntimeError("gateway down")
        yield  # pragma: no cover

    with pytest.raises(RuntimeError):
        await stage3.run_stage3(date(2026, 11, 28), runner=broken, ask=_fake_rank([]))
    assert len(calls) == stage3.MAX_CONSECUTIVE_ERRORS


async def test_stage3_saves_without_b3_when_ranking_fails(db):
    await _seed_stage2()

    async def bad_rank(prompt: str) -> str:
        return "順位は付けられません"

    out = await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner([]), ask=bad_rank)
    assert out["ranked"] is False
    _, rows, _ = await _stage3_rows()
    assert all("b3_score" not in json.loads(r.factors) for r in rows.values())
    # 順位は判断の点数の順 (同点は段 2 の順位)
    ordered = sorted(rows.values(), key=lambda r: r.rank)
    assert [r.score for r in ordered] == sorted((r.score for r in ordered), reverse=True)


async def test_stage3_skips_without_recent_stage2(db):
    assert (await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner([])))["skipped"]
    await _seed_stage2()
    out = await stage3.run_stage3(date(2026, 12, 12), runner=_fake_runner([]))
    assert out["skipped"] and out["reason"] == "段 2 の回が古い"


async def test_stage3_disables_b3_by_setting(db, monkeypatch):
    await _seed_stage2()
    monkeypatch.setattr(config.settings, "screen_stage3_rank_enabled", False, raising=False)
    prompts: list[str] = []
    out = await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner([]), ask=_fake_rank(prompts))
    assert out["ranked"] is False and prompts == []


def test_excerpt_keeps_head_and_verdict_lines():
    text = "# 見出し\n" + "あ" * 5000 + "\n短期判断（5営業日）: 中立 / 確信度: 低\n総合判断: 強気 / 確信度: 高"
    ex = stage3.excerpt(text, limit=300)
    assert ex.startswith("# 見出し") and "総合判断: 強気" in ex and len(ex) < 500


def test_batch_overrides_limits(monkeypatch):
    from batch import screen_stage3

    args = screen_stage3._parse_args(["--today", "2026-11-01", "--top", "1", "--controls", "1", "--max", "2"])
    assert (args.today, args.top, args.controls, args.max) == (date(2026, 11, 1), 1, 1, 2)
