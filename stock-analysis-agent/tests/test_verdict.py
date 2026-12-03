"""総合判断の読み取り (PROPOSAL-0014)。"""

from __future__ import annotations

import pytest
from agents.verdict import Verdict, parse_verdict


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("本文\n総合判断: 強気 / 確信度: 高", Verdict("bullish", "high")),
        ("総合判断：中立／確信度：中", Verdict("neutral", "medium")),
        ("**総合判断: 弱気** / **確信度: 低**", Verdict("bearish", "low")),
        ("総合判断: **強気** | 確信度: **中**", Verdict("bullish", "medium")),
    ],
)
def test_reads_verdict_line(text, expected):
    assert parse_verdict(text) == expected


def test_last_occurrence_wins():
    text = "例: 総合判断: 弱気 / 確信度: 低 のように書く\n...\n総合判断: 強気 / 確信度: 中"
    assert parse_verdict(text) == Verdict("bullish", "medium")


@pytest.mark.parametrize("text", ["", "総合評価は強気です", "総合判断: やや強気 / 確信度: 高", None])
def test_returns_none_when_missing(text):
    assert parse_verdict(text) is None


def test_instruction_defines_verdict_against_benchmark():
    from agents.verdict import verdict_instruction

    jp = verdict_instruction("7203.T")
    us = verdict_instruction("AAPL")
    assert "TOPIX" in jp and "21 営業日" in jp
    assert "S&P500" in us and "TOPIX" not in us
    # 読み取りの形式は変えない
    assert "総合判断: 強気 / 確信度: 高" in jp


# ---------------------------------------------------------------------------
# 5 営業日の判断 (PROPOSAL-0020 §4.5 A1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("短期判断（5営業日）: 弱気 / 確信度: 低\n総合判断: 強気 / 確信度: 高", Verdict("bearish", "low")),
        ("**短期判断(5営業日)：中立** ／ 確信度：中", Verdict("neutral", "medium")),
        ("短期判断: 強気 / 確信度: 高", Verdict("bullish", "high")),
    ],
)
def test_reads_short_verdict_line(text, expected):
    from agents.verdict import parse_short_verdict

    assert parse_short_verdict(text) == expected


def test_short_and_main_verdicts_are_not_confused():
    from agents.verdict import parse_short_verdict

    text = "短期判断（5営業日）: 弱気 / 確信度: 低\n総合判断: 強気 / 確信度: 高"
    assert parse_verdict(text) == Verdict("bullish", "high")
    # 21 営業日の判断だけのレポートから、5 営業日の判断を読まない
    assert parse_short_verdict("総合判断: 強気 / 確信度: 高") is None


def test_short_instruction_comes_before_the_last_line():
    from agents.verdict import SHORT_HORIZON_DAYS, short_verdict_instruction

    jp = short_verdict_instruction("7203.T")
    assert SHORT_HORIZON_DAYS == 5
    assert "5 営業日" in jp and "TOPIX" in jp
    assert "短期判断（5営業日）: 強気 / 確信度: 高" in jp
    assert "総合判断" in jp  # 最後の行は 21 営業日の判断のまま
