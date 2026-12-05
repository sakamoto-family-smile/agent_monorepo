"""多段の絞り込みの結果を利用者に見せる形 (PROPOSAL-0020 PR6): 保存した段 1 の点数・マイリストの順位・
分析への添え書き・今週の注目銘柄。"""

from __future__ import annotations

from datetime import date

import pytest
from agents.screening import delivery, stage3
from agents.screening.delivery import factor_shares, highlights

from tests.test_screening_stage2 import _seed_stage1
from tests.test_screening_stage3 import _fake_rank, _fake_runner, _seed_stage2, db  # noqa: F401 (段 3 のテストの fixture)

TODAY = date(2026, 11, 28)


# --- 因子の内訳 ---


def test_factor_shares_rank_within_run_and_ties_share_the_worst_place():
    scores = [
        {"ticker": "A", "factors": {"low_vol_60d": -0.1, "momentum_12_1": 0.5, "n_factors": 5, "log_mcap": 9}},
        {"ticker": "B", "factors": {"low_vol_60d": -0.3, "momentum_12_1": 0.5}},
        {"ticker": "C", "factors": {"low_vol_60d": -0.2, "momentum_12_1": 0.5}},
        {"ticker": "D", "factors": {"low_vol_60d": None}},
    ]
    shares = factor_shares(scores)
    assert shares["A"]["low_vol_60d"] == pytest.approx(1 / 3)
    assert shares["C"]["low_vol_60d"] == pytest.approx(2 / 3)
    assert shares["B"]["low_vol_60d"] == pytest.approx(1.0)
    # 全銘柄が同じ値なら 100% (強い因子にしない)。因子でない列と値のない因子は入れない
    assert shares["A"]["momentum_12_1"] == pytest.approx(1.0)
    assert "n_factors" not in shares["A"] and "log_mcap" not in shares["A"] and "D" not in shares


def test_highlights_show_only_strong_factors_strongest_first():
    out = highlights({"low_vol_60d": 0.08, "book_yield": 0.02, "momentum_12_1": 0.5, "roe": 0.25})
    assert out == ("PBR が低い (割安) (上位 2%)", "値動きが小さい (上位 8%)")
    assert highlights({"momentum_12_1": 0.001}) == ("1 年の上昇の勢い (上位 1%)",)
    assert highlights({"momentum_12_1": 0.9}) == ()


# --- 保存した段 1 の点数 ---


async def test_stored_screen_returns_top_with_names_and_factor_breakdown(db):
    await _seed_stage1("2026-11-27")
    screen = await delivery.stored_screen(top_n=10, today=TODAY)
    assert screen is not None
    assert (screen.base_date, screen.n_universe, screen.n_scored) == ("2026-11-27", 60, 58)
    assert [i.ticker for i in screen.items] == [f"{1000 + i}.T" for i in range(10)]
    top = screen.items[0]
    assert (top.rank, top.name) == (1, "銘柄1000")
    assert top.highlights == ("1 年の上昇の勢い (上位 2%)",)  # low_vol_60d は全銘柄で同じなので出さない
    assert delivery.rank_phrase(top) == "58 銘柄中 1 位 (上位 2%)"
    text = delivery.format_screen_text(screen, title="上位10")
    assert "銘柄1000 (1000.T): 58 銘柄中 1 位" in text and delivery.SCREEN_DISCLAIMER in text


async def test_stored_screen_is_none_without_a_fresh_run(db):
    assert await delivery.stored_screen(today=TODAY) is None
    await _seed_stage1("2026-11-20")
    # 既定では 4 日より古い回は使わない (その場の取得に戻す)
    assert await delivery.stored_screen(today=TODAY) is None
    assert await delivery.stored_screen(today=date(2026, 11, 23)) is not None


async def test_stored_watchlist_orders_by_rank_and_lists_tickers_outside_the_universe(db):
    await _seed_stage1("2026-11-27")
    screen = await delivery.stored_watchlist(["1030.T", "AAPL", "1002.T", "1059.T"], today=TODAY)
    assert [i.ticker for i in screen.items] == ["1002.T", "1030.T", "1059.T"]
    assert screen.items[-1].rank is None and delivery.rank_phrase(screen.items[-1]) == "点数なし (データ不足)"
    assert screen.missing == ("AAPL",)
    assert "対象外 (日本株 約 1000 銘柄に入っていない): AAPL" in delivery.format_screen_text(screen, title="マイ")


async def test_screen_note_for_an_analysis(db):
    await _seed_stage1("2026-11-27")
    note = await delivery.screen_note("1001.T", today=TODAY)
    assert "58 銘柄中 2 位 (上位 3%)" in note and "強い因子: 1 年の上昇の勢い" in note
    assert delivery.SCREEN_DISCLAIMER in note
    assert await delivery.screen_note("7203.T", today=TODAY) is None


# --- 今週の注目銘柄 ---


async def test_weekly_picks_bring_stage3_top_with_reasons_and_reports(db):
    await _seed_stage2()
    out = await stage3.run_stage3(TODAY, runner=_fake_runner([]), ask=_fake_rank([]))
    picks = await delivery.weekly_picks(TODAY)
    assert picks is not None and picks.run_id == out["run_id"] and picks.base_date == "2026-11-27"
    assert len(picks.picks) == 5  # 段 3 の上位だけ (対照は入れない)
    ranks = [p.rank for p in picks.picks]
    assert ranks == sorted(ranks)
    first = picks.picks[0]
    assert first.name and first.name.startswith("銘柄")
    assert first.verdict in {"強気 / 確信度: 高", "中立 / 確信度: 高", "弱気 / 確信度: 高"}
    assert first.stage2_reason == f"理由{first.ticker[:4]}"
    assert first.report_text and "本文" in first.report_text
    # 段 1 の強い因子 (上位 30% 以内) だけを理由に出す。段 1 の順位は銘柄コード - 999
    for p in picks.picks:
        strong = (int(p.ticker[:4]) - 999) / 58 <= 0.30
        assert bool(p.highlights) == strong
        assert all(h.startswith("1 年の上昇の勢い") for h in p.highlights)
    text = delivery.format_picks_text(picks)
    assert text.startswith("📰 今週の注目銘柄 (基準日 2026-11-27)") and delivery.PICKS_DISCLAIMER in text
    assert "選ばれた理由:" in text


async def test_weekly_picks_none_without_a_recent_stage3_run(db):
    assert await delivery.weekly_picks(TODAY) is None
    await _seed_stage2()
    await stage3.run_stage3(TODAY, runner=_fake_runner([]), ask=_fake_rank([]))
    assert await delivery.weekly_picks(date(2026, 12, 5)) is None
