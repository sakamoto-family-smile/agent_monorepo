"""EDINET の PDF をテキストにして渡す処理。pdftotext は入っていない環境があるので差し替える。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import orchestrator, panel, pdf_text

BODY = "３【事業等のリスク】\n" + "為替の変動により業績が影響を受ける。" * 20


def _fake_run(monkeypatch, stdout: str = "", error: Exception | None = None) -> list:
    calls: list = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        if error is not None:
            raise error
        return SimpleNamespace(stdout=stdout.encode())

    monkeypatch.setattr(pdf_text.subprocess, "run", run)
    return calls


def test_extract_text_drops_blank_lines(monkeypatch):
    calls = _fake_run(monkeypatch, "\f\n" + BODY.replace("\n", "\n\n \n") + "\n\f")
    assert pdf_text.extract_text(b"%PDF") == BODY
    assert calls[0][1]["input"] == b"%PDF" and calls[0][1]["timeout"] == pdf_text.TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("pdftotext"),
        subprocess.TimeoutExpired("pdftotext", 60),
        subprocess.CalledProcessError(1, "pdftotext"),
    ],
)
def test_extract_text_returns_none_on_failure(monkeypatch, error):
    _fake_run(monkeypatch, error=error)
    assert pdf_text.extract_text(b"%PDF") is None


def test_extract_text_treats_almost_empty_output_as_failure(monkeypatch):
    # poppler-data がないと、日本語が抜けて空に近いテキストが正常終了で返る
    _fake_run(monkeypatch, "1\n2\n3\n")
    assert pdf_text.extract_text(b"%PDF") is None


def _filing(document_id: str, payload: bytes):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            document_id=document_id, document_type="120", submit_date="2026-06-26",
            period_end="2026-03-31", description="有価証券報告書",
        ),
        body=SimpleNamespace(bytes_payload=payload),
        financials=None,
    )


def test_materialize_writes_text_and_reports_unreadable(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(orchestrator, "extract_text", lambda pdf: BODY if pdf == b"ok" else None)
    monkeypatch.setattr(orchestrator, "_format_xbrl_financials_section", lambda _f: "")

    section, readable = orchestrator._materialize_edinet_filings([_filing("S1", b"ok")], str(tmp_path))
    assert readable is True
    assert (tmp_path / "edinet" / "S1.txt").read_text(encoding="utf-8") == BODY
    assert f"`{tmp_path}/edinet/S1.txt`" in section and pdf_text.READING_GUIDE in section

    section, readable = orchestrator._materialize_edinet_filings(
        [_filing("S1", b"ok"), _filing("S2", b"broken")], str(tmp_path)
    )
    assert readable is False
    assert pdf_text.UNREADABLE in section and "S2.txt" not in section
    assert not list(tmp_path.rglob("*.pdf"))


def _old_snapshot(root: Path) -> Path:
    edinet = root / "6702.T" / "edinet"
    edinet.mkdir(parents=True)
    (edinet / "S1.pdf").write_bytes(b"ok")
    section = (
        "以下の法定開示書類を分析に活用してください。\n"
        "各 PDF (定性情報用) は数十〜数百ページのため、 Read tool で目次から 関連セクションを抽出。\n"
        "- 📄 `/app/var/panel/snapshots/2026Q4/6702.T/edinet/S1.pdf` — **有価証券報告書**\n"
        "- 📄 `/app/var/panel/snapshots/2026Q4/6702.T/edinet/S2.pdf` — **半期報告書**"
    )
    path = root / "6702.T" / panel.SNAPSHOT_FILE
    path.write_text(
        json.dumps(
            {
                "ticker": "6702.T", "company_name": "富士通", "quarter": "2026Q4",
                "captured_at": "2026-12-26", "ohlcv": [], "fundamentals": None,
                "edinet_section": section, "news": [],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_load_snapshot_converts_old_pdf_input_once(monkeypatch, tmp_path: Path):
    converted: list = []

    def extract(pdf: bytes) -> str:
        converted.append(pdf)
        return BODY

    monkeypatch.setattr(panel, "extract_text", extract)
    path = _old_snapshot(tmp_path)
    before = path.read_text(encoding="utf-8")

    first = panel.load_snapshot(str(path)).edinet_section
    second = panel.load_snapshot(str(path)).edinet_section

    assert first == second and converted == [b"ok"]
    assert ".pdf" not in first and "各 PDF" not in first
    assert f"`{path.parent}/edinet/S1.txt` — **有価証券報告書**" in first
    assert f"{pdf_text.UNREADABLE} — **半期報告書**" in first
    assert pdf_text.READING_GUIDE in first
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (SimpleNamespace(is_error=True, result="API Error: 422 Budget has been exceeded!"),
         orchestrator.LLMBudgetExceededError),
        (SimpleNamespace(is_error=True, result=None, errors=[], subtype="error_max_budget_usd"),
         orchestrator.AnalysisLLMError),
    ],
)
def test_error_result_raises(message, expected):
    with pytest.raises(orchestrator.AnalysisLLMError) as exc:
        orchestrator._raise_for_result(message)
    assert type(exc.value) is expected


def test_normal_result_does_not_raise():
    orchestrator._raise_for_result(SimpleNamespace(is_error=False, result="Budget has been exceeded"))
