"""多段の絞り込みの段 1 (PROPOSAL-0020): ユニバース・点数の保存・内部 API・マイグレーション。"""

from __future__ import annotations

import io
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services.db_models import ScreenRun, ScreenScore, UniverseMember

import config
from alembic import command

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t0k3n-for-tests"
SECTORS = ["情報・通信業", "電気機器", "輸送用機器"]


def _jpx_xlsx(n: int) -> bytes:
    codes = [str(1000 + i) for i in range(n)]
    df = pd.DataFrame(
        {
            "日付": ["20261031"] * (n + 1),
            "コード": codes + ["1306"],
            "銘柄名": [f"銘柄{c}" for c in codes] + ["ETF"],
            "市場・商品区分": ["プライム（内国株式）"] * n + ["ETF・ETN"],
            "33業種コード": ["-"] * (n + 1),
            "33業種区分": [SECTORS[i % 3] for i in range(n)] + ["-"],
            "17業種コード": ["-"] * (n + 1),
            "17業種区分": ["-"] * (n + 1),
            "規模コード": ["-"] * (n + 1),
            "規模区分": ["-"] * (n + 1),
        }
    )
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    return buf.getvalue()


def _fake_download(end: str = "2026-11-27"):
    """銘柄ごとに決まった値動き (コードが大きいほど上昇が強く、売買代金も大きい)。"""
    calls: list[tuple[int, str, str]] = []

    def download(tickers, start, end, **kwargs):
        calls.append((len(tickers), start, end))
        idx = pd.bdate_range(start, pd.Timestamp(end) - pd.Timedelta(days=1))
        days = np.arange(len(idx))
        close, volume = {}, {}
        for t in tickers:
            k = int(t[:4]) - 1000
            close[t] = 100 * np.exp(0.0005 * k * days / 10 + 0.01 * np.sin(days / (3 + k % 5)))
            volume[t] = np.full(len(idx), 1000.0 + 100 * k)
        frame = pd.concat({"Close": pd.DataFrame(close, index=idx), "Volume": pd.DataFrame(volume, index=idx)}, axis=1)
        return frame

    return download, calls


@pytest.fixture
async def db(tmp_path: Path, monkeypatch):
    from services import database
    from services.db_engine import dispose_engine

    await dispose_engine()
    monkeypatch.setattr(config.settings, "database_url", "", raising=False)
    monkeypatch.setattr(config.settings, "db_host", "", raising=False)
    monkeypatch.setattr(config.settings, "db_path", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(config.settings, "db_auto_create", True, raising=False)
    monkeypatch.setattr(config.settings, "screen_universe_size", 30, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage1_top", 10, raising=False)
    await database.init_db()
    yield database
    await dispose_engine()


async def _fetch_list() -> bytes:
    return _jpx_xlsx(40)


async def test_stage1_builds_universe_saves_scores_and_is_idempotent(db):
    from agents.screening.stage1 import run_stage1
    from services import screening_repo

    download, calls = _fake_download()
    result = await run_stage1(date(2026, 11, 27), fetch_list=_fetch_list, download=download)

    assert result["universe"] == 30 and result["selected"] == 10
    assert result["base_date"] == "2026-11-27"
    universe = await screening_repo.load_universe("2026-11")
    # 売買代金はコードが大きいほど大きい → 上位 30 は 1010〜1039
    assert [m["ticker"] for m in universe[:3]] == ["1039.T", "1038.T", "1037.T"]
    assert all(m["ticker"] != "1306.T" for m in universe)
    assert len(calls) == 2  # ユニバース用 (40 銘柄) と、点数用 (30 銘柄)

    runs = await screening_repo.list_runs_for_eval()
    assert len(runs) == 1
    scores = runs[0]["scores"]
    assert len(scores) == 30 and sum(s["selected"] for s in scores) == 10
    assert set(scores[0]["factors"]) == {"momentum_12_1", "reversal_1m", "high_52w", "low_vol_60d", "volume_trend"}
    assert sorted(s["rank"] for s in scores if s["rank"]) == list(range(1, 31))

    again = await run_stage1(date(2026, 11, 27), fetch_list=_fetch_list, download=download)
    assert again == {"skipped": True, "base_date": "2026-11-27"}
    assert len(calls) == 3  # ユニバースは作り直さない
    assert len(await screening_repo.list_runs_for_eval()) == 1


async def test_stage1_caps_selected_per_sector(db, monkeypatch):
    from agents.screening import stage1

    monkeypatch.setattr(stage1, "TOP_PER_SECTOR", 2)
    download, _ = _fake_download()
    await stage1.run_stage1(date(2026, 11, 27), fetch_list=_fetch_list, download=download)
    from services import screening_repo

    scores = (await screening_repo.list_runs_for_eval())[0]["scores"]
    picked = [s for s in scores if s["selected"]]
    assert len(picked) == 6  # 3 業種 × 2
    assert max(pd.Series([s["sector33"] for s in picked]).value_counts()) == 2


async def test_stage1_fails_when_prices_are_unavailable(db):
    from agents.screening.stage1 import run_stage1

    def empty(**kwargs):
        return pd.DataFrame()

    with pytest.raises(RuntimeError):
        await run_stage1(date(2026, 11, 27), fetch_list=_fetch_list, download=empty)


async def test_internal_screens_api_pages_runs(db, monkeypatch):
    from routes.internal import router
    from services import screening_repo

    for d in ("2026-11-26", "2026-11-27"):
        await screening_repo.save_run(
            stage=1, version="s1-v1", base_date=d, universe_version="2026-11", n_universe=2,
            scores=[
                {"ticker": "1000.T", "score": 0.7, "rank": 1, "selected": True, "sector33": "電気機器", "factors": {"x": 1.0}},
                {"ticker": "1001.T", "score": None, "rank": None, "sector33": "電気機器", "factors": None},
            ],
        )
    monkeypatch.setattr(config.settings, "internal_api_token", TOKEN, raising=False)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}

    first = client.get("/internal/screens", headers=headers).json()
    assert [r["base_date"] for r in first["runs"]] == ["2026-11-26"]
    run = first["runs"][0]
    assert run["n_scored"] == 1
    assert run["scores"][0] == {
        "ticker": "1000.T", "score": 0.7, "rank": 1, "selected": True, "control": False,
        "sector33": "電気機器", "factors": {"x": 1.0}, "prev_rank": None, "reason": None, "risks": None,
    }
    rest = client.get("/internal/screens", params={"since_id": first["next_since_id"], "limit": 5}, headers=headers).json()
    assert [r["base_date"] for r in rest["runs"]] == ["2026-11-27"]
    assert client.get("/internal/screens").status_code == 401


def test_migration_0006_matches_models_and_downgrades(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    monkeypatch.setattr(config.settings, "database_url", f"sqlite+aiosqlite:///{db}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))

    command.upgrade(cfg, "head")
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        inspector = sa.inspect(engine)
        for model in (UniverseMember, ScreenRun, ScreenScore):
            cols = {c["name"] for c in inspector.get_columns(model.__tablename__)}
            assert cols == {c.name for c in model.__table__.columns}
        command.downgrade(cfg, "0005_report_eval_meta")
        assert not {"universe_members", "screen_runs", "screen_scores"} & set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_build_scores_v2_fills_missing_fundamentals_and_records_n_factors():
    from agents.screening.stage1 import build_scores
    from stock_factors import FACTOR_NAMES, FACTOR_NAMES_V2, FUNDAMENTAL_FACTORS, SIZE

    rng = np.random.default_rng(1)
    tickers = [f"{1000 + i}.T" for i in range(6)]
    idx = pd.bdate_range("2025-10-01", periods=300)
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (300, 6)), axis=0)), index=idx, columns=tickers)
    # 決算の数字のない銘柄は、値動きでは一番強い
    close[tickers[-1]] = np.linspace(50, 200, 300)
    volume = pd.DataFrame(1e6, index=idx, columns=tickers)
    fund = pd.DataFrame(rng.normal(size=(6, 6)), index=tickers, columns=[*FUNDAMENTAL_FACTORS, SIZE])
    fund.loc[tickers[-1]] = np.nan
    members = [{"ticker": t, "sector33": "電気機器"} for t in tickers]

    scores = {s["ticker"]: s for s in build_scores(close, volume, members, top_n=1, fundamentals=fund)}

    assert scores[tickers[0]]["factors"]["n_factors"] == len(FACTOR_NAMES_V2)
    assert scores[tickers[-1]]["factors"]["n_factors"] == len(FACTOR_NAMES)
    # 決算の因子が中立の 0.5 で入るので、点数は値動きの因子だけの平均より下がる
    assert scores[tickers[-1]]["score"] < 0.9
