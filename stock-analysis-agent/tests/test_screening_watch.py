"""マイリストの見張り (PROPOSAL-0020 PR6): 段 1 の順位の急変・1 人あたりの上限・同じ銘柄の分析を 1 回に・再試行。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from agents.screening import watch
from agents.screening.watch import Move, SentLog, alert_text, find_moves
from services import screening_repo

import config
from tests.test_screening_stage3 import db  # noqa: F401 (段 3 のテストの fixture)

TODAY = date(2026, 11, 28)


def _scores(ranks: dict[str, int | None]) -> dict[str, dict]:
    return {t: {"ticker": t, "rank": r} for t, r in ranks.items()}


def test_find_moves_threshold_cap_and_order():
    prev = _scores({"A": 5, "B": 50, "C": 90, "D": 10, "E": None})
    now = _scores({"A": 60, "B": 45, "C": 15, "D": 80, "E": 3})
    wl = {"U1": [{"ticker": t} for t in "ABCDEF"], "U2": [{"ticker": "A", "name": "エー"}]}
    out = find_moves(wl, prev, now, n_prev=100, n_now=100, threshold=0.30, per_user=2, names={"C": "シー"})
    # U1: C (−0.75)・D (+0.70)・A (+0.55) のうち大きい 2 件。B は動きが小さく、E は前週の点数なし、F は回にない
    assert [(m.user_id, m.ticker) for m in out] == [("U1", "C"), ("U1", "D"), ("U2", "A")]
    assert out[0].name == "シー" and out[2].name == "エー"
    assert out[0].delta == pytest.approx(-0.75) and out[1].delta == pytest.approx(0.70)


def test_alert_text_says_direction_and_is_not_advice():
    m = Move("U", "7203.T", "トヨタ", rank_prev=10, rank_now=400, share_prev=0.01, share_now=0.40)
    text = alert_text(m, base_prev="2026-11-20", base_now="2026-11-27")
    assert "トヨタ (7203.T)" in text and "下がりました" in text
    assert "2026-11-20: 10 位 (上位 1%) → 2026-11-27: 400 位 (上位 40%)" in text
    assert "投資助言" in text


def test_sent_log_survives_reload(tmp_path: Path):
    log = SentLog(tmp_path / "s.json")
    log.mark(3, "U1", "A")
    assert SentLog(tmp_path / "s.json").sent(3, "U1", "A")
    assert not log.sent(4, "U1", "A") and not log.sent(3, "U2", "A")


async def _seed(base_date: str, ranks: dict[str, int | None]) -> int:
    scores = [
        {"ticker": t, "score": None if r is None else 1.0 / r, "rank": r, "selected": False, "sector33": "電気機器",
         "factors": {}}
        for t, r in ranks.items()
    ]
    return await screening_repo.save_run(
        stage=1, version="s1-v1", base_date=base_date, universe_version="2026-11", n_universe=len(scores),
        scores=scores,
    )


@pytest.fixture
def settings(monkeypatch, tmp_path):
    monkeypatch.setattr(config.settings, "watchlist_alert_user_ids", "U1,U2")
    monkeypatch.setattr(config.settings, "watchlist_alert_move", 0.30)
    monkeypatch.setattr(config.settings, "watchlist_alert_max_per_user", 3)
    monkeypatch.setattr(config.settings, "watchlist_alert_max_analyses", 6)
    monkeypatch.setattr(config.settings, "screener_max_age_days", 4)
    monkeypatch.setattr(config.settings, "data_dir", str(tmp_path))


def _fakes(fail: set[str] | None = None):
    analyzed, delivered = [], []

    async def analyze(ticker, name):
        analyzed.append(ticker)
        if fail and ticker in fail:
            raise RuntimeError("boom")
        return f"result:{ticker}"

    async def deliver(to, preface, result):
        delivered.append((to, result, preface))

    return analyzed, delivered, analyze, deliver


RANKS_PREV = {f"{1000 + i}.T": i + 1 for i in range(10)}
RANKS_NOW = {**RANKS_PREV, "1000.T": 9, "1001.T": 10, "1009.T": 1}  # 1000・1001 が下がり、1009 が上がる


async def test_alerts_analyze_each_ticker_once_and_send_to_watchers(db, settings):
    await _seed("2026-11-20", RANKS_PREV)
    await _seed("2026-11-27", RANKS_NOW)
    await db.add_watchlist_item("U1", "1000.T", "銘柄1000")
    await db.add_watchlist_item("U1", "1005.T", None)
    await db.add_watchlist_item("U2", "1000.T", None)
    await db.add_watchlist_item("U2", "1009.T", None)
    await db.add_watchlist_item("U3", "1001.T", None)  # 見張りを希望していない
    analyzed, delivered, analyze, deliver = _fakes()
    out = await watch.run_watchlist_alerts(TODAY, analyze=analyze, deliver=deliver)
    assert sorted(analyzed) == ["1000.T", "1009.T"]
    assert sorted((to, r) for to, r, _ in delivered) == [
        ("U1", "result:1000.T"), ("U2", "result:1000.T"), ("U2", "result:1009.T")
    ]
    assert out["sent"] == 3 and out["prev_base_date"] == "2026-11-20"
    # 再試行・2 回目では同じ回を送らない
    analyzed2, delivered2, analyze2, deliver2 = _fakes()
    await watch.run_watchlist_alerts(TODAY, analyze=analyze2, deliver=deliver2)
    assert analyzed2 == [] and delivered2 == []


async def test_alerts_cap_analyses_and_retry_failed_ones(db, settings, monkeypatch):
    monkeypatch.setattr(config.settings, "watchlist_alert_max_analyses", 1)
    await _seed("2026-11-20", RANKS_PREV)
    await _seed("2026-11-27", RANKS_NOW)
    for t in ("1000.T", "1009.T"):
        await db.add_watchlist_item("U1", t, None)
    analyzed, delivered, analyze, deliver = _fakes(fail={"1009.T"})
    with pytest.raises(RuntimeError, match="1009.T"):
        await watch.run_watchlist_alerts(TODAY, analyze=analyze, deliver=deliver)
    # 動きの大きい 1009 (−0.9) から 1 件だけ。失敗したので送っていない
    assert analyzed == ["1009.T"] and delivered == []
    analyzed, delivered, analyze, deliver = _fakes()
    out = await watch.run_watchlist_alerts(TODAY, analyze=analyze, deliver=deliver)
    assert analyzed == ["1009.T"] and out["skipped_over_limit"] == ["1000.T"]


@pytest.mark.parametrize(
    ("users", "runs", "reason"),
    [
        ("", [("2026-11-20", RANKS_PREV), ("2026-11-27", RANKS_NOW)], "WATCHLIST_ALERT_USER_IDS が空"),
        ("U1", [], "段 1 の新しい回がない"),
        ("U1", [("2026-11-20", RANKS_PREV)], "段 1 の新しい回がない"),
        ("U1", [("2026-11-25", RANKS_PREV), ("2026-11-27", RANKS_NOW)], "前週の段 1 の回がない"),
    ],
)
async def test_alerts_skip_without_users_or_runs(db, settings, monkeypatch, users, runs, reason):
    monkeypatch.setattr(config.settings, "watchlist_alert_user_ids", users)
    for base, ranks in runs:
        await _seed(base, ranks)
    out = await watch.run_watchlist_alerts(TODAY, analyze=None, deliver=None)
    assert out == {"skipped": True, "reason": reason, **({"base_date": "2026-11-27"} if "前週" in reason else {})}
