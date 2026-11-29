"""固定パネルの定義と、再実行用に保存する入力 (PROPOSAL-0018 §4.5)。

- 固定パネル: `data/eval/panel.json` の 18 銘柄を毎週分析する。銘柄を入れ替えたら版を上げる
- 再実行: パネルのうち `replay: true` の 5 銘柄について、ある週の入力 (株価・ファンダメンタルズ・
  EDINET の抜粋・ニュースの検索結果) を保存し、以後は毎週その入力のまま分析し直す。
  入力が同じなので、判断が変わればモデルかプロンプトの変化だと分かる。保存する入力は四半期ごとに新しくする

保存先は ``{PANEL_SNAPSHOT_DIR}/snapshots/{四半期}/{銘柄}/`` (input.json と EDINET の PDF)。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_APP_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT_FILE = "input.json"
# 保存するニュースの検索結果の上限 (1 件・全体)。プロンプトが長くなりすぎないようにする
MAX_NEWS_RESULT_CHARS = 6000
MAX_NEWS_ITEMS = 6


@dataclass(frozen=True)
class PanelMember:
    ticker: str
    name: str
    group: str  # it / control
    sector_etf: str | None = None
    replay: bool = False


@dataclass(frozen=True)
class Panel:
    version: str
    members: tuple[PanelMember, ...]

    @property
    def replay_members(self) -> tuple[PanelMember, ...]:
        return tuple(m for m in self.members if m.replay)


def load_panel(path: str | os.PathLike[str]) -> Panel:
    """パネル定義を読む。相対パスはリポジトリ (コンテナでは /app) を基準にする。"""
    p = Path(path)
    if not p.is_absolute():
        p = _APP_ROOT / p
    raw = json.loads(p.read_text(encoding="utf-8"))
    members = tuple(
        PanelMember(
            ticker=m["ticker"],
            name=m.get("name") or m["ticker"],
            group=m.get("group", "control"),
            sector_etf=m.get("sector_etf"),
            replay=bool(m.get("replay", False)),
        )
        for m in raw["members"]
    )
    tickers = [m.ticker for m in members]
    if len(set(tickers)) != len(tickers):
        raise ValueError("panel.json に同じ銘柄が 2 回あります")
    return Panel(version=str(raw["version"]), members=members)


def quarter_of(day: date) -> str:
    return f"{day.year}Q{(day.month - 1) // 3 + 1}"


@dataclass(frozen=True)
class Snapshot:
    """再実行に使う、ある週の分析の入力。"""

    ticker: str
    company_name: str
    quarter: str
    captured_at: str
    ohlcv: list[dict[str, Any]]
    fundamentals: dict[str, Any] | None
    edinet_section: str = ""
    edinet_ok: bool = True
    edinet_filings: int = 0
    news: list[dict[str, str]] = field(default_factory=list)
    uri: str = ""

    @property
    def snapshot_id(self) -> str:
        return f"{self.quarter}:{self.ticker}"


def _ticker_dir(root: str, quarter: str, ticker: str) -> Path:
    return Path(root) / "snapshots" / quarter / ticker


def latest_snapshot_uri(root: str, ticker: str) -> str | None:
    """その銘柄の、いちばん新しい四半期の保存した入力。"""
    base = Path(root) / "snapshots"
    if not base.is_dir():
        return None
    for quarter in sorted((p.name for p in base.iterdir() if p.is_dir()), reverse=True):
        candidate = base / quarter / ticker / SNAPSHOT_FILE
        if candidate.is_file():
            return str(candidate)
    return None


def needs_snapshot(root: str, ticker: str, today: date) -> bool:
    """今の四半期の入力をまだ保存していなければ True (四半期ごとに新しくする)。"""
    uri = latest_snapshot_uri(root, ticker)
    return uri is None or Path(uri).parent.parent.name != quarter_of(today)


def save_snapshot(
    root: str,
    *,
    ticker: str,
    company_name: str,
    today: date,
    ohlcv: list[dict[str, Any]],
    fundamentals: dict[str, Any] | None,
    edinet_section: str,
    edinet_pdfs: list[str],
    edinet_ok: bool,
    edinet_filings: int,
    news: list[dict[str, str]],
) -> Snapshot:
    """入力を保存する。EDINET の PDF も写し、本文の中のパスを写した先に書き換える。"""
    quarter = quarter_of(today)
    target = _ticker_dir(root, quarter, ticker)
    pdf_dir = target / "edinet"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    section = edinet_section
    for src in edinet_pdfs:
        if not os.path.isfile(src):
            continue
        dst = pdf_dir / os.path.basename(src)
        shutil.copyfile(src, dst)
        section = section.replace(src, str(dst))
    snap = Snapshot(
        ticker=ticker,
        company_name=company_name,
        quarter=quarter,
        captured_at=datetime.now().isoformat(timespec="seconds"),
        ohlcv=ohlcv,
        fundamentals=fundamentals,
        edinet_section=section,
        edinet_ok=edinet_ok,
        edinet_filings=edinet_filings,
        news=trim_news(news),
        uri=str(target / SNAPSHOT_FILE),
    )
    payload = {k: v for k, v in snap.__dict__.items() if k != "uri"}
    tmp = target / (SNAPSHOT_FILE + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(target / SNAPSHOT_FILE)
    logger.info("panel snapshot saved: %s", snap.uri)
    return snap


def load_snapshot(uri: str) -> Snapshot:
    raw = json.loads(Path(uri).read_text(encoding="utf-8"))
    return Snapshot(**raw, uri=uri)


def trim_news(news: list[dict[str, str]]) -> list[dict[str, str]]:
    out = []
    for item in news[:MAX_NEWS_ITEMS]:
        out.append(
            {
                "query": str(item.get("query", ""))[:200],
                "result": str(item.get("result", ""))[:MAX_NEWS_RESULT_CHARS],
            }
        )
    return out


def format_news_section(news: list[dict[str, str]]) -> str:
    """保存したニュースの検索結果を、プロンプトに入れる文字列にする。"""
    if not news:
        return "（保存した検索結果はありません）"
    parts = []
    for i, item in enumerate(news, 1):
        parts.append(f"### 検索 {i}: {item.get('query') or '—'}\n{item.get('result') or ''}")
    return "\n\n".join(parts)


__all__ = [
    "Panel",
    "PanelMember",
    "Snapshot",
    "format_news_section",
    "latest_snapshot_uri",
    "load_panel",
    "load_snapshot",
    "needs_snapshot",
    "quarter_of",
    "save_snapshot",
    "trim_news",
]
