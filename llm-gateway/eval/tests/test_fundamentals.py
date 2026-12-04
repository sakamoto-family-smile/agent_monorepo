"""決算の数字の取り込みと、時価総額に使う日足の保存 (PROPOSAL-0020 PR3)。"""

from datetime import date

import httpx
import numpy as np
import pandas as pd

from llm_eval import fundamentals, screening


def _rows(start: int, n: int) -> list[dict]:
    return [
        {
            "id": i, "doc_id": f"D{i}", "ticker": "7203.T", "doc_type": "120", "submit_date": f"2026-06-{10 + i:02d}",
            "period_end": "2026-03-31", "period_kind": "FY", "status": "ok" if i % 3 else "empty",
            "values": {"net_profit": float(i)} if i % 3 else None,
        }
        for i in range(start, start + n)
    ]


def _client(rows: list[dict], seen: list[dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/screens":
            return httpx.Response(200, json={"runs": [], "next_since_id": 0})
        since = int(request.url.params["since_id"])
        limit = int(request.url.params["limit"])
        seen.append({"since_id": since, "limit": limit})
        page = [r for r in rows if r["id"] > since][:2]
        return httpx.Response(200, json={"fundamentals": page, "next_since_id": page[-1]["id"] if page else since})

    return httpx.Client(base_url="http://agent", transport=httpx.MockTransport(handler))


def test_ingest_pages_through_and_resumes(engine):
    seen: list[dict] = []
    assert fundamentals.ingest_fundamentals(engine, _client(_rows(1, 5), seen)) == 5
    assert [s["since_id"] for s in seen] == [0, 2, 4, 5]
    filings = fundamentals.load_filings(engine)
    # 読めなかった書類 (empty) は返さない
    assert sorted(filings["doc_id"]) == ["D1", "D2", "D4", "D5"]
    assert filings.set_index("doc_id").loc["D2", "net_profit"] == 2.0
    assert str(filings["submit_date"].iloc[0]) .startswith("2026-06-1")

    seen.clear()
    assert fundamentals.ingest_fundamentals(engine, _client(_rows(1, 7), seen)) == 2
    assert seen[0]["since_id"] == 5
    assert len(fundamentals.load_filings(engine, ["7203.T"])) == 5
    assert fundamentals.load_filings(engine, ["6758.T"]).empty


def test_screen_daily_also_ingests_fundamentals_and_tolerates_old_agents(engine):
    seen: list[dict] = []
    out = screening.run_daily(engine, _client(_rows(1, 3), seen), date(2026, 6, 30), fetch=lambda *a, **k: None)
    assert out["fundamentals"] == 3

    def old_agent(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/internal/screens":
            return httpx.Response(200, json={"runs": [], "next_since_id": 0})
        return httpx.Response(404)

    client = httpx.Client(base_url="http://agent", transport=httpx.MockTransport(old_agent))
    assert screening.run_daily(engine, client, date(2026, 6, 30))["fundamentals"] == 0


def test_split_bars_are_saved_and_not_refetched(engine):
    idx = pd.bdate_range("2025-01-01", periods=30)
    calls: list[list[str]] = []

    def fetch(tickers, start, end, **kwargs):
        calls.append(list(tickers))
        close = pd.DataFrame({t: np.linspace(100, 130, len(idx)) for t in tickers}, index=idx)
        splits = pd.DataFrame(0.0, index=idx, columns=list(tickers))
        if "A.T" in tickers:
            splits.loc[idx[10], "A.T"] = 3.0
        return close, splits

    close, splits = fundamentals.load_split_bars(engine, ["A.T", "B.T"], date(2025, 1, 1), date(2025, 2, 11), fetch=fetch)
    assert calls == [["A.T", "B.T"]]
    assert close.shape == (30, 2) and close["A.T"].iloc[-1] == 130.0
    assert splits.loc[idx[10], "A.T"] == 3.0 and splits["B.T"].sum() == 0.0
    again, _ = fundamentals.load_split_bars(engine, ["A.T", "B.T"], date(2025, 1, 1), date(2025, 2, 11), fetch=fetch)
    assert len(calls) == 1
    pd.testing.assert_frame_equal(close, again)
