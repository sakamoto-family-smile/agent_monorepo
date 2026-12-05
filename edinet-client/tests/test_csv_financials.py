"""`csv_financials` (EDINET の type=5 の CSV) のテスト。

実際の CSV と同じ形 (UTF-16・タブ区切り・9 列) の小さな zip を作って読む。
"""

from __future__ import annotations

import io
import zipfile
from datetime import date

from edinet_client import CsvFinancials, parse_financials_csv, parse_text_sections

HEADER = ["要素ID", "項目名", "コンテキストID", "相対年度", "連結・個別", "期間・時点", "ユニットID", "単位", "値"]


def _zip(rows: list[tuple[str, str, str]], *, name: str = "jpcrp030000-asr-001_E00001-000_2024-03-31_01_2024-06-20.csv") -> bytes:
    lines = ["\t".join(f'"{h}"' for h in HEADER)]
    for element, ctx, value in rows:
        lines.append("\t".join(f'"{x}"' for x in (element, "", ctx, "", "", "", "", "", value)))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("XBRL_TO_CSV/jpaud-aai-cc-001_E00001-000.csv", "﻿x".encode("utf-16"))
        zf.writestr(f"XBRL_TO_CSV/{name}", "\n".join(lines).encode("utf-16"))
    return buf.getvalue()


DEI = [
    ("jpdei_cor:SecurityCodeDEI", "FilingDateInstant", "72030"),
    ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "Japan GAAP"),
    ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
]


def test_annual_report_reads_current_prior_and_shares() -> None:
    rows = [
        *DEI,
        ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "FY"),
        ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2024-03-31"),
        ("jppfs_cor:NetSales", "CurrentYearDuration", "1000"),
        ("jppfs_cor:NetSales", "Prior1YearDuration", "900"),
        ("jppfs_cor:OperatingIncome", "CurrentYearDuration", "100"),
        ("jppfs_cor:OperatingIncome", "Prior1YearDuration", "80"),
        ("jppfs_cor:ProfitLossAttributableToOwnersOfParent", "CurrentYearDuration", "60"),
        # 個別の値 (軸付き) は読まない
        ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "500"),
        ("jppfs_cor:NetAssets", "CurrentYearInstant", "700"),
        ("jppfs_cor:NonControllingInterests", "CurrentYearInstant", "50"),
        ("jpcrp_cor:NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc", "FilingDateInstant", "1000000"),
        ("jpcrp_cor:TotalNumberOfSharesHeldTreasurySharesEtc", "CurrentYearInstant", "10000"),
    ]
    got = parse_financials_csv(_zip(rows))
    assert got.security_code == "72030"
    assert got.period_kind == "FY"
    assert got.period_end == date(2024, 3, 31)
    assert got.consolidated is True
    assert (got.net_sales, got.prior_net_sales) == (1000, 900)
    assert (got.operating_profit, got.prior_operating_profit) == (100, 80)
    assert got.net_profit == 60
    # 有報では前期 1 年分 = 前年の同じ期間
    assert got.prior_year_net_sales == 900
    # 純資産 − 非支配株主持分
    assert got.equity == 650
    assert (got.shares_issued, got.treasury_shares) == (1_000_000, 10_000)
    assert got.has_data


def test_semiannual_report_uses_interim_contexts_and_prior_year() -> None:
    rows = [
        *DEI,
        ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "HY"),
        ("jpdei_cor:CurrentPeriodEndDateDEI", "FilingDateInstant", "2026-09-30"),
        ("jppfs_cor:NetSales", "InterimDuration", "600"),
        ("jppfs_cor:NetSales", "Prior1InterimDuration", "500"),
        ("jpcrp_cor:NetSalesSummaryOfBusinessResults", "Prior1YearDuration", "1100"),
        ("jppfs_cor:ProfitLossAttributableToOwnersOfParent", "InterimDuration", "40"),
        ("jppfs_cor:ProfitLossAttributableToOwnersOfParent", "Prior1InterimDuration", "30"),
        ("jpcrp_cor:ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults", "Prior1YearDuration", "70"),
        ("jppfs_cor:NetAssets", "InterimInstant", "800"),
    ]
    got = parse_financials_csv(_zip(rows, name="jpcrp040300-ssr-001_E00001-000.csv"))
    assert got.period_kind == "HY"
    assert (got.net_sales, got.prior_net_sales, got.prior_year_net_sales) == (600, 500, 1100)
    assert (got.net_profit, got.prior_net_profit) == (40, 30)
    assert got.prior_year_net_profit == 70
    assert got.equity == 800


def test_quarterly_report_uses_ytd_contexts() -> None:
    rows = [
        *DEI,
        ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "Q2"),
        ("jppfs_cor:NetSales", "CurrentYTDDuration", "300"),
        ("jppfs_cor:NetSales", "Prior1YTDDuration", "250"),
        ("jppfs_cor:NetAssets", "CurrentQuarterInstant", "400"),
    ]
    got = parse_financials_csv(_zip(rows))
    assert got.period_kind == "Q2"
    assert (got.net_sales, got.prior_net_sales) == (300, 250)
    assert got.equity == 400


def test_ifrs_equity_attributable_to_owners_is_preferred() -> None:
    rows = [
        ("jpigp_cor:RevenueIFRS", "CurrentYearDuration", "1000"),
        ("jpigp_cor:EquityAttributableToOwnersOfParentIFRS", "CurrentYearInstant", "300"),
        ("jpigp_cor:EquityIFRS", "CurrentYearInstant", "350"),
    ]
    got = parse_financials_csv(_zip(rows))
    assert got.net_sales == 1000
    assert got.equity == 300


def test_blank_and_dash_values_are_none() -> None:
    rows = [("jppfs_cor:NetSales", "CurrentYearDuration", "－"), ("jppfs_cor:OperatingIncome", "CurrentYearDuration", "")]
    got = parse_financials_csv(_zip(rows))
    assert got.net_sales is None and got.operating_profit is None
    assert not got.has_data


def test_invalid_zip_returns_empty() -> None:
    got = parse_financials_csv(b"not a zip", document_id="S100X")
    assert got == CsvFinancials()


def test_zip_without_jpcrp_csv_returns_empty() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("XBRL_TO_CSV/jpaud-aai-cc-001.csv", "x".encode("utf-16"))
    assert not parse_financials_csv(buf.getvalue()).has_data


def test_non_consolidated_company_reads_solo_contexts() -> None:
    rows = [
        ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "false"),
        ("jpdei_cor:TypeOfCurrentPeriodDEI", "FilingDateInstant", "FY"),
        ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "3300"),
        ("jppfs_cor:NetSales", "Prior1YearDuration_NonConsolidatedMember", "1100"),
        ("jppfs_cor:OperatingIncome", "CurrentYearDuration_NonConsolidatedMember", "380"),
        ("jppfs_cor:ProfitLoss", "CurrentYearDuration_NonConsolidatedMember", "240"),
        # 株主資本等変動計算書の内訳 (ほかの軸) は読まない
        ("jppfs_cor:ProfitLoss", "CurrentYearDuration_NonConsolidatedMember_RetainedEarningsMember", "999"),
        ("jppfs_cor:NetAssets", "CurrentYearInstant_NonConsolidatedMember", "590"),
        ("jppfs_cor:NetAssets", "CurrentYearInstant_NonConsolidatedMember_CapitalStockMember", "93"),
        ("jpcrp_cor:NumberOfIssuedSharesAsOfFilingDateIssuedSharesTotalNumberOfSharesEtc", "FilingDateInstant", "5000"),
        ("jpcrp_cor:TotalNumberOfSharesHeldTreasurySharesEtc", "CurrentYearInstant", "100"),
    ]
    got = parse_financials_csv(_zip(rows))
    assert got.consolidated is False
    assert (got.net_sales, got.prior_net_sales) == (3300, 1100)
    assert (got.operating_profit, got.net_profit) == (380, 240)
    assert got.equity == 590
    assert (got.shares_issued, got.treasury_shares) == (5000, 100)


def test_consolidated_company_ignores_solo_values() -> None:
    rows = [
        ("jpdei_cor:WhetherConsolidatedFinancialStatementsArePreparedDEI", "FilingDateInstant", "true"),
        ("jppfs_cor:NetSales", "CurrentYearDuration_NonConsolidatedMember", "500"),
        ("jppfs_cor:OperatingIncome", "CurrentYearDuration", "100"),
    ]
    got = parse_financials_csv(_zip(rows))
    assert got.net_sales is None and got.operating_profit == 100


def test_us_gaap_company_reads_summary_of_business_results() -> None:
    rows = [
        ("jpdei_cor:AccountingStandardsDEI", "FilingDateInstant", "US GAAP"),
        ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "1000"),
        ("jpcrp_cor:RevenuesUSGAAPSummaryOfBusinessResults", "Prior1YearDuration", "900"),
        ("jpcrp_cor:OperatingIncomeLossUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "70"),
        ("jpcrp_cor:NetIncomeLossAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults", "CurrentYearDuration", "35"),
        ("jpcrp_cor:EquityAttributableToOwnersOfParentUSGAAPSummaryOfBusinessResults", "CurrentYearInstant", "2000"),
        ("jpcrp_cor:TotalAssetsUSGAAPSummaryOfBusinessResults", "CurrentYearInstant", "2700"),
    ]
    got = parse_financials_csv(_zip(rows))
    assert (got.net_sales, got.prior_net_sales, got.operating_profit, got.net_profit) == (1000, 900, 70, 35)
    assert (got.equity, got.total_assets) == (2000, 2700)


# --- 文章のブロック (段 2 の入力。PROPOSAL-0020 PR4) ---


def test_text_sections_reads_risks_and_management_analysis_and_trims() -> None:
    long = "あ" * 5000
    body = _zip(
        [
            *DEI,
            ("jpcrp_cor:BusinessRisksTextBlock", "FilingDateInstant", "３ 【事業等のリスク】 当社は　為替の変動に\n\n影響を受けます。"),
            ("jpcrp_cor:ManagementAnalysisOfFinancialPositionOperatingResultsAndCashFlowsTextBlock", "FilingDateInstant", long),
            ("jpcrp_cor:OverviewOfCorporateGovernanceTextBlock", "FilingDateInstant", "読まない"),
        ]
    )
    sections = parse_text_sections(body, max_chars=100)
    assert sections["business_risks"] == "３ 【事業等のリスク】 当社は 為替の変動に 影響を受けます。"
    assert len(sections["management_analysis"]) == 100
    assert set(sections) == {"business_risks", "management_analysis"}


def test_text_sections_missing_or_broken_zip_is_empty() -> None:
    assert parse_text_sections(_zip(DEI)) == {}
    assert parse_text_sections(b"not a zip") == {}
