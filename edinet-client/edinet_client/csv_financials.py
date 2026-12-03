"""EDINET の「XBRL を CSV にした zip」(API の type=5) から決算の数字を読む (PROPOSAL-0020 PR3)。

Arelle を使わずに読めるので軽い。過去の検証で数万件を読むために使う。

CSV は UTF-16 のタブ区切りで、列は「要素ID・項目名・コンテキストID・相対年度・連結・個別・期間・時点・
ユニットID・単位・値」。読むのは、コンテキストID に軸 (``_…Member``) が付いていない行だけ。
連結の財務諸表を作る会社は連結の値、作らない会社は個別の値がそこに入る。

期間のコンテキストは書類の種類で変わる。

| 書類 | 当期 (期間) | 前年の同じ期間 | 当期末 (時点) |
|---|---|---|---|
| 有価証券報告書 | CurrentYearDuration | Prior1YearDuration | CurrentYearInstant |
| 半期報告書 | InterimDuration | Prior1InterimDuration | InterimInstant |
| 四半期報告書 | CurrentYTDDuration (期首からの累計) | Prior1YTDDuration | CurrentQuarterInstant |

半期・四半期の書類には、前期 1 年分 (Prior1YearDuration) の主要な数字も「主要な経営指標等」に載るので、
1 通の書類だけで直近 12 か月 (前期 + 当期の累計 − 前年の同じ累計) を出せる。
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict

from edinet_client._xbrl_parser import _CONCEPT_CANDIDATES

logger = logging.getLogger(__name__)

PeriodKind = Literal["FY", "HY", "Q1", "Q2", "Q3", "other"]

_CURRENT = ("CurrentYearDuration", "InterimDuration", "CurrentYTDDuration")
_PRIOR = {
    "CurrentYearDuration": "Prior1YearDuration",
    "InterimDuration": "Prior1InterimDuration",
    "CurrentYTDDuration": "Prior1YTDDuration",
}
_INSTANT = ("CurrentYearInstant", "InterimInstant", "CurrentQuarterInstant")
_PRIOR_YEAR = "Prior1YearDuration"
# XBRL の読み取りと同じ候補に、「主要な経営指標等」の名前を足す (半期・四半期の前期 1 年分はここにしかない)
_FLOW: dict[str, tuple[str, ...]] = {
    **_CONCEPT_CANDIDATES,
    "net_profit": (
        *_CONCEPT_CANDIDATES["net_profit"],
        "ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults",
        "NetIncomeLossSummaryOfBusinessResults",
    ),
}
_FILING = "FilingDateInstant"

# 親会社の株主に帰属する持分。なければ 純資産 − 非支配株主持分 − 新株予約権
_EQUITY = ("EquityAttributableToOwnersOfParentIFRS", "EquityAttributableToOwnersOfParent")
_EQUITY_FALLBACK = (
    "NetAssets",
    "NetAssetsSummaryOfBusinessResults",
    "EquityIFRS",
    "Equity",
)
_ISSUED = (
    "NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc",
    "TotalNumberOfIssuedSharesSummaryOfBusinessResults",
)
_TREASURY = ("TotalNumberOfSharesHeldTreasurySharesEtc",)


class CsvFinancials(BaseModel):
    """1 通の書類の決算の数字 (円・株)。見つからない項目は None。"""

    model_config = ConfigDict(frozen=True)

    security_code: str | None = None
    period_kind: PeriodKind = "other"
    period_end: date | None = None
    fiscal_year_end: date | None = None
    accounting_standard: str | None = None
    consolidated: bool | None = None
    # 当期 (有報は 1 年、半期・四半期は期首からの累計)
    net_sales: float | None = None
    operating_profit: float | None = None
    ordinary_profit: float | None = None
    net_profit: float | None = None
    # 前年の同じ期間
    prior_net_sales: float | None = None
    prior_operating_profit: float | None = None
    prior_ordinary_profit: float | None = None
    prior_net_profit: float | None = None
    # 前期 1 年分 (半期・四半期の書類で直近 12 か月を出すため。有報では前年の同じ期間と同じ)
    prior_year_net_sales: float | None = None
    prior_year_operating_profit: float | None = None
    prior_year_ordinary_profit: float | None = None
    prior_year_net_profit: float | None = None
    # 当期末
    equity: float | None = None
    total_assets: float | None = None
    # 株数 (発行済は提出日、自己株式は当期末)
    shares_issued: float | None = None
    treasury_shares: float | None = None

    @property
    def has_data(self) -> bool:
        return any(
            v is not None
            for v in (self.net_sales, self.operating_profit, self.net_profit, self.equity)
        )


def _read_rows(zip_bytes: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv") and "/jpcrp" in f"/{n.split('/')[-1]}"]
        if not names:
            return []
        raw = zf.read(names[0])
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text), delimiter="\t"))
    return rows[1:]


def _number(value: str) -> float | None:
    value = value.strip().replace(",", "")
    if not value or value in ("－", "-", "―"):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value.strip()) if value else None
    except ValueError:
        return None


def parse_financials_csv(zip_bytes: bytes, *, document_id: str | None = None) -> CsvFinancials:
    """type=5 の zip から決算の数字を読む。読めなければ値がすべて None のものを返す。"""
    try:
        rows = _read_rows(zip_bytes)
    except (zipfile.BadZipFile, UnicodeDecodeError, KeyError) as exc:
        logger.warning("invalid EDINET CSV zip (document_id=%s): %s", document_id, exc)
        return CsvFinancials()
    if not rows:
        return CsvFinancials()

    # (要素の名前, コンテキストID) → 値。軸の付いたコンテキストは読まない
    facts: dict[tuple[str, str], str] = {}
    for r in rows:
        if len(r) < 9 or "Member" in r[2]:
            continue
        facts.setdefault((r[0].split(":")[-1], r[2]), r[8])
    contexts = {ctx for _, ctx in facts}

    def text(name: str) -> str | None:
        return facts.get((name, _FILING))

    def num(names: tuple[str, ...], ctx: str | None) -> float | None:
        if ctx is None:
            return None
        for name in names:
            v = facts.get((name, ctx))
            if v is not None and (x := _number(v)) is not None:
                return x
        return None

    current = next((c for c in _CURRENT if c in contexts), None)
    prior = _PRIOR.get(current) if current else None
    instant = next((c for c in _INSTANT if c in contexts), None)

    def flow(field: str, ctx: str | None) -> float | None:
        return num(_FLOW[field], ctx)

    equity = num(_EQUITY, instant)
    if equity is None:
        net_assets = num(_EQUITY_FALLBACK, instant)
        if net_assets is not None:
            minority = num(("NonControllingInterests",), instant) or 0.0
            rights = num(("SubscriptionRightsToShares",), instant) or 0.0
            equity = net_assets - minority - rights

    kind = (text("TypeOfCurrentPeriodDEI") or "").strip()
    consolidated = text("WhetherConsolidatedFinancialStatementsArePreparedDEI")
    issued = num(_ISSUED, _FILING)
    if issued is None:
        issued = num(_ISSUED, instant)
    return CsvFinancials(
        security_code=(text("SecurityCodeDEI") or "").strip() or None,
        period_kind=kind if kind in ("FY", "HY", "Q1", "Q2", "Q3") else "other",  # type: ignore[arg-type]
        period_end=_date(text("CurrentPeriodEndDateDEI")),
        fiscal_year_end=_date(text("CurrentFiscalYearEndDateDEI")),
        accounting_standard=(text("AccountingStandardsDEI") or "").strip() or None,
        consolidated=None if consolidated is None else consolidated.strip().lower() == "true",
        net_sales=flow("net_sales", current),
        operating_profit=flow("operating_profit", current),
        ordinary_profit=flow("ordinary_profit", current),
        net_profit=flow("net_profit", current),
        prior_net_sales=flow("net_sales", prior),
        prior_operating_profit=flow("operating_profit", prior),
        prior_ordinary_profit=flow("ordinary_profit", prior),
        prior_net_profit=flow("net_profit", prior),
        prior_year_net_sales=flow("net_sales", _PRIOR_YEAR),
        prior_year_operating_profit=flow("operating_profit", _PRIOR_YEAR),
        prior_year_ordinary_profit=flow("ordinary_profit", _PRIOR_YEAR),
        prior_year_net_profit=flow("net_profit", _PRIOR_YEAR),
        equity=equity,
        total_assets=flow("total_assets", instant),
        shares_issued=issued,
        treasury_shares=num(_TREASURY, instant),
    )
