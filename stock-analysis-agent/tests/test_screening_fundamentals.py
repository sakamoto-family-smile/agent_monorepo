"""段 1 の版 2 (PROPOSAL-0020 PR3): EDINET の決算の数字の取り込み・段 1 への組み込み・内部 API・マイグレーション。"""

from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import sqlalchemy as sa
from alembic.config import Config
from edinet_client import DocumentBody, DocumentMetadata
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services.db_models import EdinetIndexDay, Fundamental

import config
from alembic import command

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "t0k3n-for-tests"
HEADER = ["要素ID", "項目名", "コンテキストID", "相対年度", "連結・個別", "期間・時点", "ユニットID", "単位", "値"]


def _csv_zip(code: str, kind: str, end: str, net_profit: float, *, shares: float = 1000.0) -> bytes:
    ctx = {"FY": ("CurrentYearDuration", "Prior1YearDuration", "CurrentYearInstant")}.get(
        kind, ("InterimDuration", "Prior1InterimDuration", "InterimInstant")
    )
    rows = [
        ("jpdei_cor:SecurityCodeDEI", "FilingDateInstant", f"{code}0"),
        ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", kind),
        ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", end),
        ("jppfs_cor:NetSales", ctx[0], "1000"),
        ("jppfs_cor:NetSales", ctx[1], "900"),
        ("jppfs_cor:OperatingIncome", ctx[0], "120"),
        ("jppfs_cor:OperatingIncome", ctx[1], "100"),
        ("jppfs_cor:ProfitLossAttributableToOwnersOfParent", ctx[0], str(net_profit)),
        ("jppfs_cor:ProfitLossAttributableToOwnersOfParent", ctx[1], str(net_profit / 2)),
        ("jpcrp_cor:ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults", "Prior1YearDuration", str(net_profit)),
        ("jppfs_cor:NetAssets", ctx[2], "5000"),
        ("jpcrp_cor:NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc", "FilingDateInstant", str(shares)),
    ]
    lines = ["\t".join(HEADER)] + ["\t".join((e, "", c, "", "", "", "", "", v)) for e, c, v in rows]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("XBRL_TO_CSV/jpcrp030000-asr-001_E00001-000.csv", "\n".join(lines).encode("utf-16"))
    return buf.getvalue()


def _meta(doc_id: str, code: str, doc_type: str, submit: str, description: str = "") -> DocumentMetadata:
    return DocumentMetadata(
        document_id=doc_id,
        edinet_code=f"E{code}",
        securities_code=f"{code}0",
        submitter_name=f"会社{code}",
        document_type=doc_type,
        submit_date=date.fromisoformat(submit),
        description=description,
        xbrl_flag=True,
    )


class FakeClient:
    """EdinetClient の代わり。日ごとの書類一覧と、書類ごとの CSV の zip を返す。"""

    def __init__(self, lists: dict[str, list[DocumentMetadata]], bodies: dict[str, bytes], failing: set[str] = frozenset()):
        self.lists, self.bodies, self.failing = lists, bodies, set(failing)
        self.listed: list[str] = []
        self.downloaded: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def list_documents(self, target: date):
        self.listed.append(target.isoformat())
        return self.lists.get(target.isoformat(), [])

    async def download(self, document_id: str, *, content_type: str = "pdf"):
        assert content_type == "csv_zip"
        self.downloaded.append(document_id)
        if document_id in self.failing:
            raise RuntimeError("boom")
        from datetime import UTC, datetime

        return DocumentBody(
            document_id=document_id, content_type="csv_zip", bytes_payload=self.bodies[document_id],
            fetched_at=datetime.now(UTC), from_cache=False,
        )


@pytest.fixture
async def db(tmp_path: Path, monkeypatch):
    from services import database
    from services.db_engine import dispose_engine

    await dispose_engine()
    monkeypatch.setattr(config.settings, "database_url", "", raising=False)
    monkeypatch.setattr(config.settings, "db_host", "", raising=False)
    monkeypatch.setattr(config.settings, "db_path", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(config.settings, "db_auto_create", True, raising=False)
    await database.init_db()
    yield database
    await dispose_engine()


def _fixture_client() -> FakeClient:
    lists = {
        "2026-06-19": [
            _meta("S1", "1000", "120", "2026-06-19"),
            _meta("S9", "9999", "120", "2026-06-19"),  # ユニバース外
        ],
        "2026-08-10": [
            _meta("Q1", "1000", "140", "2026-08-10", "四半期報告書－第10期第1四半期"),  # 第 1 四半期は読まない
            _meta("X1", "1000", "180", "2026-08-10"),  # 臨時報告書は一覧にも残さない
        ],
        "2026-11-12": [
            _meta("H1", "1000", "160", "2026-11-12"),
            _meta("H2", "1001", "160", "2026-11-12"),
            _meta("Q2", "1002", "140", "2026-11-12", "四半期報告書－第10期第2四半期"),
        ],
    }
    bodies = {
        "S1": _csv_zip("1000", "FY", "2026-03-31", 100.0),
        "H1": _csv_zip("1000", "HY", "2026-09-30", 60.0),
        "H2": b"not a zip",
        "Q2": _csv_zip("1002", "Q2", "2026-09-30", 10.0),
    }
    return FakeClient(lists, bodies)


async def test_sync_reads_targets_once_and_remembers_scanned_days(db):
    from agents.screening.fundamentals import sync_fundamentals
    from services import fundamentals_repo

    client = _fixture_client()
    tickers = ["1000.T", "1001.T", "1002.T"]
    result = await sync_fundamentals(
        tickers, today=date(2026, 11, 13), since=date(2026, 6, 1), index_days=400, max_docs=10,
        client_factory=lambda: client,
    )
    assert result["read"] == {"ok": 3, "empty": 1, "error": 0}
    # 新しい書類から読む。ユニバース外・第 1 四半期は読まない
    assert client.downloaded == ["H1", "H2", "Q2", "S1"]
    assert result["index"]["documents"] == 6  # 120/140/160 だけ (180 は残さない)

    filings = await fundamentals_repo.load_filings(tickers)
    got = filings.set_index("doc_id")
    assert set(got.index) == {"S1", "H1", "Q2"}
    assert got.loc["H1", "ticker"] == "1000.T" and got.loc["H1", "period_kind"] == "HY"
    assert got.loc["H1", "submit_date"] == "2026-11-12" and got.loc["H1", "period_end"] == "2026-09-30"
    assert got.loc["H1", "net_profit"] == 60.0 and got.loc["H1", "prior_year_net_profit"] == 60.0
    assert await fundamentals_repo.count_by_status() == {"ok": 3, "empty": 1}

    # 2 回目は一覧も書類も取り直さない
    again = _fixture_client()
    result = await sync_fundamentals(
        tickers, today=date(2026, 11, 13), since=date(2026, 6, 1), index_days=400, max_docs=10,
        client_factory=lambda: again,
    )
    assert again.listed == [] and again.downloaded == []
    assert result["read"] == {"ok": 0, "empty": 0, "error": 0}


async def test_sync_limits_days_and_docs_per_run_and_retries_failures(db):
    from agents.screening.fundamentals import sync_fundamentals

    client = _fixture_client()
    client.failing = {"H1"}
    result = await sync_fundamentals(
        ["1000.T"], today=date(2026, 11, 13), since=date(2026, 6, 1), index_days=1, max_docs=5,
        client_factory=lambda: client,
    )
    # 1 日だけ (いちばん新しい平日) を取る
    assert client.listed == ["2026-11-12"]
    assert result["read"]["error"] == 1

    retry = _fixture_client()
    await sync_fundamentals(
        ["1000.T"], today=date(2026, 11, 13), since=date(2026, 6, 1), index_days=1, max_docs=5,
        client_factory=lambda: retry,
    )
    # 失敗した書類は次の回に取り直す。一覧は続きの日 (11-11) を取る
    assert "H1" in retry.downloaded
    assert retry.listed == ["2026-11-11"]


def test_days_to_scan_skips_weekends_and_scanned_days():
    from agents.screening.fundamentals import days_to_scan

    got = days_to_scan({"2026-11-12"}, date(2026, 11, 6), date(2026, 11, 13), 4)
    assert [d.isoformat() for d in got] == ["2026-11-13", "2026-11-11", "2026-11-10", "2026-11-09"]


def _fake_download_with_splits():
    def download(tickers, start, end, **kwargs):
        idx = pd.bdate_range(start, pd.Timestamp(end) - pd.Timedelta(days=1))
        days = np.arange(len(idx))
        close, volume, splits = {}, {}, {}
        for t in tickers:
            k = int(t[:4]) - 1000
            close[t] = 100 * np.exp(0.0005 * k * days / 10 + 0.01 * np.sin(days / (3 + k % 5)))
            volume[t] = np.full(len(idx), 1000.0 + 100 * k)
            splits[t] = np.zeros(len(idx))
        frames = {"Close": pd.DataFrame(close, index=idx), "Volume": pd.DataFrame(volume, index=idx)}
        if kwargs.get("actions"):
            frames["Stock Splits"] = pd.DataFrame(splits, index=idx)
        return pd.concat(frames, axis=1)

    return download


async def test_stage1_v2_adds_fundamental_factors(db, monkeypatch):
    from agents.screening.stage1 import run_stage1
    from services import fundamentals_repo, screening_repo
    from stock_factors import FACTOR_NAMES_V2, SIZE

    monkeypatch.setattr(config.settings, "screen_universe_size", 30, raising=False)
    monkeypatch.setattr(config.settings, "screen_stage1_top", 10, raising=False)
    monkeypatch.setattr(config.settings, "screen_fundamentals_enabled", True, raising=False)
    from tests.test_screening_stage1 import _jpx_xlsx

    async def fetch_list() -> bytes:
        return _jpx_xlsx(40)

    values = {"net_profit": 100.0, "equity": 1000.0, "shares_issued": 10.0, "net_sales": 500.0,
              "prior_net_sales": 400.0, "operating_profit": 50.0, "prior_operating_profit": 40.0}
    await fundamentals_repo.save(
        [
            {"doc_id": "A", "ticker": "1039.T", "doc_type": "120", "submit_date": "2026-06-20",
             "period_end": "2026-03-31", "period_kind": "FY", "status": "ok", "values": values},
            # 基準日の当日に出た書類は使わない
            {"doc_id": "B", "ticker": "1038.T", "doc_type": "160", "submit_date": "2026-11-27",
             "period_end": "2026-09-30", "period_kind": "HY", "status": "ok", "values": values},
        ]
    )
    result = await run_stage1(date(2026, 11, 27), fetch_list=fetch_list, download=_fake_download_with_splits())
    assert result["version"] == "s1-v2"
    runs = await screening_repo.list_runs_for_eval()
    assert runs[0]["version"] == "s1-v2"
    scores = {s["ticker"]: s for s in runs[0]["scores"]}
    assert set(scores["1039.T"]["factors"]) == {*FACTOR_NAMES_V2, SIZE, "n_factors"}
    assert scores["1039.T"]["factors"]["earnings_yield"] > 0
    assert scores["1039.T"]["factors"][SIZE] is not None
    assert scores["1038.T"]["factors"]["earnings_yield"] is None
    # 決算の数字がない銘柄も、値動きの因子で点数は付く
    assert scores["1010.T"]["score"] is not None


async def test_internal_fundamentals_api_pages(db, monkeypatch):
    from routes.internal import router
    from services import fundamentals_repo

    await fundamentals_repo.save(
        [
            {"doc_id": f"D{i}", "ticker": "1000.T", "doc_type": "120", "submit_date": f"2026-06-{10 + i}",
             "period_end": "2026-03-31", "period_kind": "FY", "status": "ok", "values": {"net_profit": float(i)}}
            for i in range(3)
        ]
    )
    monkeypatch.setattr(config.settings, "internal_api_token", TOKEN, raising=False)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    first = client.get("/internal/fundamentals", params={"limit": 2}, headers=headers).json()
    assert [r["doc_id"] for r in first["fundamentals"]] == ["D0", "D1"]
    assert first["fundamentals"][1]["values"] == {"net_profit": 1.0}
    rest = client.get("/internal/fundamentals", params={"since_id": first["next_since_id"]}, headers=headers).json()
    assert [r["doc_id"] for r in rest["fundamentals"]] == ["D2"]
    assert client.get("/internal/fundamentals").status_code == 401


def test_migration_0008_matches_models_and_downgrades(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    monkeypatch.setattr(config.settings, "database_url", f"sqlite+aiosqlite:///{db}")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))

    command.upgrade(cfg, "head")
    engine = sa.create_engine(f"sqlite:///{db}")
    try:
        inspector = sa.inspect(engine)
        for model in (Fundamental, EdinetIndexDay):
            cols = {c["name"] for c in inspector.get_columns(model.__tablename__)}
            assert cols == {c.name for c in model.__table__.columns}
        command.downgrade(cfg, "0007_report_short_verdict")
        assert not {"fundamentals", "edinet_index_days"} & set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
