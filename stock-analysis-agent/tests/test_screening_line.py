"""LINE への組み込み (PROPOSAL-0020 PR6): 保存した点数の「スクリーニング」・「注目銘柄」・分析への添え書き。

設定が既定 (SCREENER_SOURCE=live、WEEKLY_PICKS_USER_IDS 空、添え書きなし) のときは今までと同じ動きであることも確かめる。
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from agents.screening import delivery, stage3
from models.stock import ScreenerCandidate, ScreenerResult
from services import line_handler
from services.blob_store import reset_blob_stores
from services.line_client import LineTextEvent

import config
from tests.test_analysis_delivery import _StubClient
from tests.test_screening_stage2 import _seed_stage1
from tests.test_screening_stage3 import _fake_rank, _fake_runner, _seed_stage2, db  # noqa: F401 (段 3 のテストの fixture)


def _deps(client):
    return line_handler.HandlerDeps(line_client=client, schedule_background=lambda f: None)


def _ev(text: str, user_id: str = "U_a") -> LineTextEvent:
    return LineTextEvent(event_type="text", line_user_id=user_id, reply_token="rt", text=text)


@pytest.fixture
def live(monkeypatch):
    """その場の取得 (run_screener) の呼び出しを記録する。"""
    calls = []

    async def fake(req):
        calls.append(req)
        return ScreenerResult(
            screened_at="2026-11-28T00:00:00Z",
            market=req.market,
            total_scanned=1,
            candidates=[ScreenerCandidate(rank=1, ticker="LIVE.T", current_price=1.0, price_change_pct=0.0, score=1.0)],
        )

    monkeypatch.setattr(line_handler, "run_screener", fake)
    return calls


@pytest.fixture
def today(monkeypatch):
    monkeypatch.setattr(delivery, "_today", lambda: date(2026, 11, 28))


def _flex_text(reply: dict) -> str:
    return json.dumps(reply["contents"], ensure_ascii=False)


# --- スクリーニング ---


async def test_screen_stays_live_by_default(db, live, today):
    await _seed_stage1("2026-11-27")
    client = _StubClient()
    await line_handler._handle_text(_ev("スクリーニング"), _deps(client))
    assert len(live) == 1 and "LIVE.T" in _flex_text(client.replies[0])


async def test_screen_uses_stored_scores_when_enabled(db, live, today, monkeypatch):
    monkeypatch.setattr(config.settings, "screener_source", "scores")
    await _seed_stage1("2026-11-27")
    client = _StubClient()
    await line_handler._handle_text(_ev("スクリーニング"), _deps(client))
    assert live == []
    reply = client.replies[0]
    assert reply["type"] == "flex" and "基準日 2026-11-27" in reply["alt_text"]
    bubbles = reply["contents"]["contents"]
    assert len(bubbles) == 11  # 上位 10 と注意書き
    first = json.dumps(bubbles[0], ensure_ascii=False)
    assert "#1 1000.T" in first and "銘柄1000" in first and "分析 1000.T" in first
    assert delivery.SCREEN_DISCLAIMER in json.dumps(bubbles[-1], ensure_ascii=False)


async def test_screen_falls_back_to_live_without_a_fresh_run_or_for_other_markets(db, live, today, monkeypatch):
    monkeypatch.setattr(config.settings, "screener_source", "scores")
    client = _StubClient()
    await line_handler._handle_text(_ev("スクリーニング"), _deps(client))  # 段 1 の回がない
    await _seed_stage1("2026-11-27")
    await line_handler._handle_text(_ev("スクリーニング US"), _deps(client))
    assert [c.market for c in live] == ["JP", "US"]


async def test_screen_my_shows_watchlist_ranks_and_tickers_outside_the_universe(db, live, today, monkeypatch):
    monkeypatch.setattr(config.settings, "screener_source", "scores")
    await _seed_stage1("2026-11-27")
    for t in ("1010.T", "AAPL"):
        await db.add_watchlist_item("U_a", t, None)
    client = _StubClient()
    await line_handler._handle_text(_ev("スクリーニング マイ"), _deps(client))
    assert live == []
    text = _flex_text(client.replies[0])
    assert "#11 1010.T" in text and "対象外: AAPL" in text


# --- 注目銘柄 ---


async def test_picks_command_only_for_listed_users(db, monkeypatch):
    client = _StubClient()
    await line_handler._handle_text(_ev("注目銘柄"), _deps(client))
    assert client.replies[-1]["text"] == line_handler.PICKS_NOT_ALLOWED_TEXT
    monkeypatch.setattr(config.settings, "weekly_picks_user_ids", "U_a")
    await line_handler._handle_text(_ev("注目銘柄"), _deps(client))
    assert client.replies[-1]["text"] == line_handler.PICKS_EMPTY_TEXT


async def test_picks_command_replies_with_reports_and_disclaimer(db, monkeypatch, today):
    monkeypatch.setattr(config.settings, "weekly_picks_user_ids", "U_x, U_a")
    monkeypatch.setattr(line_handler, "store_report_html", lambda text: f"https://example.test/r/{len(text)}.html")
    await _seed_stage2()
    await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner([]), ask=_fake_rank([]))
    client = _StubClient()
    await line_handler._handle_text(_ev("注目銘柄"), _deps(client))
    reply = client.replies[0]
    assert reply["type"] == "flex" and reply["alt_text"] == "今週の注目銘柄 (基準日 2026-11-27)"
    bubbles = reply["contents"]["contents"]
    assert len(bubbles) == 6  # 上位 5 と注意書き
    assert "📖 レポートを読む" in json.dumps(bubbles[0], ensure_ascii=False)
    assert delivery.PICKS_DISCLAIMER in json.dumps(bubbles[-1], ensure_ascii=False)


async def test_push_weekly_picks_to_every_listed_user(db, monkeypatch, today):
    monkeypatch.setattr(config.settings, "weekly_picks_user_ids", "U_x,U_y")
    await _seed_stage2()
    await stage3.run_stage3(date(2026, 11, 28), runner=_fake_runner([]), ask=_fake_rank([]))
    client = _StubClient()
    picks = await delivery.weekly_picks()
    assert await line_handler.push_weekly_picks(_deps(client), picks) == 2
    assert [p["to"] for p in client.pushes] == ["U_x", "U_y"]


def test_help_mentions_picks_only_when_enabled(monkeypatch):
    assert "注目銘柄" not in line_handler._help_text()
    monkeypatch.setattr(config.settings, "weekly_picks_user_ids", "U_a")
    assert "・注目銘柄 — 直近の注目銘柄を表示" in line_handler._help_text()


# --- 分析への添え書き ---


async def _analyze_and_deliver(client):
    async def runner(req):
        return line_handler.AnalyzeResult(ticker="1001.T", company_name="銘柄1001", report_text="本文")

    deps = line_handler.HandlerDeps(line_client=client, schedule_background=lambda f: None, analyze_runner=runner)
    reset_blob_stores()
    await line_handler.run_and_deliver_analysis(deps, to="U_a", target="1001.T")


async def test_screen_note_follows_a_japanese_analysis_only_when_enabled(db, today):
    await _seed_stage1("2026-11-27")
    client = _StubClient()
    await _analyze_and_deliver(client)
    assert not any("参考" in p.get("text", "") for p in client.pushes)


async def test_screen_note_is_pushed_after_the_analysis(db, today, monkeypatch):
    monkeypatch.setattr(config.settings, "analysis_screen_note_enabled", True)
    await _seed_stage1("2026-11-27")
    client = _StubClient()
    await _analyze_and_deliver(client)
    note = client.pushes[-1]
    assert note["type"] == "text" and "58 銘柄中 2 位" in note["text"] and delivery.SCREEN_DISCLAIMER in note["text"]
