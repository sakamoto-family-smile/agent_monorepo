import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import AsyncIterator, Optional

from claude_agent_sdk import query, ClaudeAgentOptions

from analytics_platform.observability.hashing import sha256_prefixed
from models.stock import AnalysisRequest, AnalysisReport, FundamentalData, OHLCVData, SentimentData
from agents.ticker_resolver import resolve_ticker
from agents.data_collection import fetch_ohlcv, fetch_ohlcv_as_of, fetch_fundamentals
from agents.technical_analysis import compute_indicators
from agents.chart_generator import generate_chart
from agents.forecast import MonteCarloForecaster, ForecastResult
from agents.market_calendar import market_for_ticker
from agents.edinet_collector import EdinetFilingResult, collect_filings
from agents import llm_options
from agents import panel as panel_mod
from agents.pdf_text import READING_GUIDE, UNREADABLE, extract_text
from agents.verdict import (
    parse_short_verdict,
    parse_verdict,
    short_verdict_instruction,
    verdict_definition,
    verdict_instruction,
)
from instrumentation import get_analytics_logger, get_content_router, get_tracer
from services.database import ReportEvaluation, save_report
from config import settings

logger = logging.getLogger(__name__)

# Claude Agent SDK の `query()` 1 メッセージあたりの待機 timeout (秒)。
#
# EDINET 統合 (proposal 0006 Phase 1d+) が入る前は yfinance + Brave Search のみで
# 30 秒以内に応答していたため 120 秒で十分だったが、 Phase 1d 以降の経路では
# Claude が書類を Read tool で何度か読みつつ最終レポートをまとめるため、
# **個別メッセージ間で 100 秒級の沈黙が現実的に発生する** (diag3 で 108 秒の gap
# を観測)。 default を 300 秒 (5 分) に引き上げ、 env で override 可能のままにする。
_INTER_MESSAGE_TIMEOUT = int(os.getenv("AGENT_MESSAGE_TIMEOUT_SECONDS", "300"))


# SDK が 1 メッセージで受け取れる大きさ (既定は 1MB)。超えると分析ごと落ちる
_MAX_BUFFER_BYTES = 10 * 1024 * 1024


class AnalysisLLMError(RuntimeError):
    """LLM がエラーで終わった、または本文を返さなかった。レポートは保存しない。"""


class LLMBudgetExceededError(AnalysisLLMError):
    """gateway のキーの予算を使い切った。リセットまで何度頼んでも失敗する。"""


_FORECAST_DISCLAIMER = (
    "この予測は過去の値動きから推計したモンテカルロ・シミュレーション（統計的試算）であり、"
    "将来の株価を保証するものでも投資助言でもありません。投資判断は自己責任で行ってください。"
)


def _format_forecast_summary(forecast: "ForecastResult | None") -> str:
    """Render the simulated percentile bands as factual text for the LLM.

    These numbers come from the simulation; the prompt instructs the model to use
    them verbatim and never fabricate price targets.
    """
    if forecast is None or not forecast.bands:
        return ""
    bands = forecast.bands
    end = forecast.dates[-1] if forecast.dates else ""
    lines = [
        f"予測期間: 翌営業日〜{forecast.horizon_days}営業日先（最終日: {end}）",
        f"起点価格（現在値）: {forecast.last_price:.2f}",
        f"{forecast.horizon_days}営業日先の予測レンジ:",
    ]
    for p in sorted(bands.keys()):
        lines.append(f"  P{p}: {bands[p][-1]:.2f}")
    lines.append(f"（注）{_FORECAST_DISCLAIMER}")
    return "\n".join(lines)


_SYSTEM_PROMPT = (
    "あなたは日本の株式市場に精通したプロのアナリストです。"
    "データに基づいた客観的な分析を行い、日本語でレポートを作成してください。"
)


def _prompt_version(
    ticker: str, *, replay: bool = False, as_of: bool = False, short_verdict: bool = False
) -> str:
    """プロンプト一式 (システムプロンプトと指示の雛形) のハッシュ。データを差し替えても変わらない。

    判断の比較相手が市場で変わるので、市場ごとに版が分かれる。再実行 (保存したニュースを使う)、
    過去の日付の分析 (検索なし)、5 営業日の判断を足した形も、それぞれ別の版になる。基準日そのものでは変わらない。
    """
    template = _build_analysis_prompt(
        ticker=ticker,
        company_name="{company}",
        ohlcv_summary="{ohlcv}",
        technical_summary="{technical}",
        fundamental_summary="{fundamental}",
        edinet_section="{edinet}",
        forecast_summary="{forecast}",
        news_section="{news}" if replay else "",
        as_of="{as_of}" if as_of else None,
        short_verdict=short_verdict,
    ).replace(ticker, "{ticker}")
    return hashlib.sha256((_SYSTEM_PROMPT + "\n" + template).encode()).hexdigest()[:12]


def _build_analysis_prompt(
    ticker: str,
    company_name: Optional[str],
    ohlcv_summary: str,
    technical_summary: str,
    fundamental_summary: str,
    edinet_section: str = "",
    forecast_summary: str = "",
    news_section: str = "",
    as_of: date | str | None = None,
    short_verdict: bool = False,
) -> str:
    """``news_section`` を渡すと再実行の形にする。検索の代わりに、保存したニュースの検索結果を使わせる。

    ``as_of`` を渡すと過去の日付の分析の形にする (PROPOSAL-0020 §4.5.1)。基準日の時点で分析させ、検索は使わせない。
    ``short_verdict`` なら、最後の行の前に 5 営業日の判断も書かせる (§4.5 A1)。
    """
    name = company_name or ticker
    forecast_block = (
        f"\n\n## 価格予測（モンテカルロ統計シミュレーション）\n{forecast_summary}"
        if forecast_summary
        else ""
    )
    # Number this instruction after the (optional) EDINET item: 6 normally, 7 if EDINET present.
    forecast_item_no = 7 if edinet_section else 6
    forecast_instr = (
        f"\n{forecast_item_no}. **価格予測の解説**: 上記「価格予測」のパーセンタイル値（P10〜P90）を"
        "**この prompt に記載された数値のみ**を用いて解説してください。"
        "新たな価格目標を自分で計算・創作してはいけません。"
        f"解説の最後に必ず次の免責文を含めてください: 「{_FORECAST_DISCLAIMER}」"
        if forecast_summary
        else ""
    )
    edinet_block = f"\n\n## EDINET 法定開示\n{edinet_section}" if edinet_section else ""
    news_block = f"\n\n## ニュース（保存した検索結果）\n{news_section}" if news_section else ""
    if as_of is not None:
        sentiment_instr = (
            "ニュースの検索は使えません。上記の価格・出来高の動きと開示書類から、基準日の時点の市場センチメントを推し量ってください"
        )
    elif news_section:
        sentiment_instr = "上記「ニュース（保存した検索結果）」だけを使って市場センチメントを分析してください（検索は使えません）"
    else:
        sentiment_instr = (
            f'Brave Searchを使って最新ニュースを検索し、市場センチメントを分析してください（キーワード: "{name} 株価 ニュース"）'
        )
    as_of_block = (
        f"\n\n## 基準日\nこの分析の基準日は {as_of} です。データは基準日までのものだけを載せています。"
        "基準日より後の出来事・株価・決算は知らないものとして、基準日の時点で分析してください。"
        if as_of is not None
        else ""
    )
    verdict_lines = (
        f"{short_verdict_instruction(ticker)}\n{verdict_instruction(ticker)}"
        if short_verdict
        else verdict_instruction(ticker)
    )
    edinet_instr = (
        "\n6. **EDINET 法定開示の活用**: 上記の有価証券報告書 / 四半期報告書を活用してください。 "
        "**主要財務数値 (XBRL 抽出) は本 prompt に表として含まれている**ので、 YoY や "
        "セグメント比較は表の数値を直接使い、 定性情報 (中期経営計画 / 事業等のリスク等) は "
        "上記のテキストから該当箇所を Grep で探し、 Read tool で一部だけ読んで引用してください"
        if edinet_section
        else ""
    )
    return f"""あなたは株式アナリストです。以下のデータを元に、{name}（{ticker}）の詳細な投資分析レポートを日本語で作成してください。{as_of_block}

## 価格データ（直近）
{ohlcv_summary}

## テクニカル指標
{technical_summary}

## ファンダメンタルズ
{fundamental_summary}{edinet_block}{news_block}{forecast_block}

## 分析指示
1. **テクニカル分析**: トレンド、サポート/レジスタンス、オシレーター（RSI, MACD）、ボリンジャーバンドの状態を分析してください
2. **ファンダメンタル分析**: バリュエーション（PER, PBR）、収益性、財務健全性を評価してください
3. **センチメント分析**: {sentiment_instr}
4. **総合評価**: 強気/中立/弱気の判断と、その根拠を明確に示してください（{verdict_definition(ticker)}）
5. **リスク要因**: 主要なダウンサイドリスクを列挙してください{edinet_instr}{forecast_instr}

レポートは投資家が意思決定に使えるよう、具体的かつ客観的に記述してください。
{verdict_lines}"""


def _format_ohlcv_summary(ohlcv) -> str:
    if not ohlcv:
        return "データなし"
    latest = ohlcv[-1]
    oldest = ohlcv[0]
    change = ((latest.close - oldest.close) / oldest.close * 100) if oldest.close else 0
    return (
        f"期間: {oldest.date} ～ {latest.date}\n"
        f"現在値: {latest.close:.2f}\n"
        f"始値(期間初): {oldest.open:.2f}\n"
        f"期間高値: {max(r.high for r in ohlcv):.2f}\n"
        f"期間安値: {min(r.low for r in ohlcv):.2f}\n"
        f"期間騰落率: {change:+.2f}%"
    )


def _format_technical_summary(tech) -> str:
    if not tech:
        return "データなし"
    lines = []
    if tech.sma_20: lines.append(f"SMA20: {tech.sma_20:.2f}")
    if tech.sma_50: lines.append(f"SMA50: {tech.sma_50:.2f}")
    if tech.ema_20: lines.append(f"EMA20: {tech.ema_20:.2f}")
    if tech.rsi_14: lines.append(f"RSI(14): {tech.rsi_14:.2f}")
    if tech.macd: lines.append(f"MACD: {tech.macd:.4f}")
    if tech.macd_signal: lines.append(f"MACDシグナル: {tech.macd_signal:.4f}")
    if tech.bb_upper: lines.append(f"BB上限: {tech.bb_upper:.2f}")
    if tech.bb_lower: lines.append(f"BB下限: {tech.bb_lower:.2f}")
    return "\n".join(lines) or "データなし"


def _format_fundamental_summary(fund) -> str:
    if not fund:
        return "データなし"
    lines = []
    if fund.pe_ratio: lines.append(f"PER: {fund.pe_ratio:.2f}倍")
    if fund.pb_ratio: lines.append(f"PBR: {fund.pb_ratio:.2f}倍")
    if fund.market_cap: lines.append(f"時価総額: {fund.market_cap/1e8:.0f}億")
    if fund.dividend_yield: lines.append(f"配当利回り: {fund.dividend_yield*100:.2f}%")
    if fund.eps: lines.append(f"EPS: {fund.eps:.2f}")
    if fund.roe: lines.append(f"ROE: {fund.roe*100:.2f}%")
    if fund.sector: lines.append(f"セクター: {fund.sector}")
    if fund.industry: lines.append(f"業種: {fund.industry}")
    return "\n".join(lines) or "データなし"


def _materialize_edinet_filings(
    filings: list[EdinetFilingResult], workspace_dir: str
) -> tuple[str, bool]:
    """EDINET 書類の本文をテキストで workspace に書き出し、prompt に組み込む文字列を返す。

    2 つ目の戻り値は、全部の書類の本文を書き出せたか。書き出せない書類は、本文なしで一覧に残す。

    Phase 2b 以降は XBRL から抽出した Tier 1+2 構造化数値も markdown 表として
    prompt に直接埋め込み、 Claude の数値計算 (YoY / セグメント比較等) を支援する。

    PDF のままでは丸ごと読まれて 1 回数ドルかかるため、テキストにして Grep と Read の
    部分読みで使わせる。
    """
    edinet_dir = os.path.join(workspace_dir, "edinet")
    os.makedirs(edinet_dir, exist_ok=True)

    lines: list[str] = [
        "以下の法定開示書類を分析に活用してください。",
        READING_GUIDE,
        "**主要財務数値 (XBRL 抽出)** は本 prompt に直接掲載してあるので、 そのまま "
        "計算 (YoY / セグメント比較等) に利用してください。",
        "",
    ]

    # 書類リスト + financials
    all_readable = True
    for filing in filings:
        path = _edinet_text_path(workspace_dir, filing)
        text = extract_text(filing.body.bytes_payload)
        if text is not None:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                logger.exception(
                    "failed to write EDINET text document_id=%s",
                    filing.metadata.document_id,
                )
                text = None
        if text is None:
            all_readable = False
        m = filing.metadata
        type_label = _document_type_label(str(m.document_type))
        location = f"`{path}`" if text is not None else UNREADABLE
        lines.append(
            f"- 📄 {location} — **{type_label}** ({m.submit_date}、 "
            f"期末: {m.period_end or '—'}、 {m.description})"
        )

    financials_section = _format_xbrl_financials_section(filings)
    if financials_section:
        lines.append("")
        lines.append(financials_section)

    return "\n".join(lines), all_readable


def _edinet_text_path(workspace_dir: str, filing: EdinetFilingResult) -> str:
    return os.path.join(workspace_dir, "edinet", f"{filing.metadata.document_id}.txt")


def _format_xbrl_financials_section(filings: list[EdinetFilingResult]) -> str:
    """XBRL Tier 1 + Tier 2 数値を markdown 表として整形する。

    全件 financials=None なら空文字を返す (Claude prompt に section を追加しない)。
    """
    enriched = [f for f in filings if f.financials is not None]
    if not enriched:
        return ""

    out: list[str] = ["### 主要財務数値 (XBRL 抽出、 連結ベース、 円単位)"]

    # Tier 1: 期末順 (古い順) の表
    out.append("")
    out.append("#### Tier 1: 連結 P/L / BS 主要項目")
    out.append("")
    out.append("| 期末 | 種別 | 売上 | 営業利益 | 経常利益 | 純利益 | 総資産 | 純資産 |")
    out.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for f in enriched:
        fin = f.financials
        assert fin is not None
        type_label = _document_type_label(str(f.metadata.document_type))
        out.append(
            f"| {fin.fiscal_year_end or f.metadata.period_end or '—'} "
            f"| {type_label} "
            f"| {_fmt_amount(fin.net_sales)} "
            f"| {_fmt_amount(fin.operating_profit)} "
            f"| {_fmt_amount(fin.ordinary_profit)} "
            f"| {_fmt_amount(fin.net_profit)} "
            f"| {_fmt_amount(fin.total_assets)} "
            f"| {_fmt_amount(fin.net_assets)} |"
        )

    # Tier 2: セグメント情報 (最新の有報 1 件分のみ)
    annual_with_segments = next(
        (
            f
            for f in reversed(enriched)
            if f.financials and f.financials.segments
        ),
        None,
    )
    if annual_with_segments and annual_with_segments.financials:
        out.append("")
        out.append(
            f"#### Tier 2: セグメント別売上 / 営業利益 "
            f"(期末 {annual_with_segments.financials.fiscal_year_end or '—'})"
        )
        out.append("")
        out.append("| セグメント | 売上 | 営業利益 |")
        out.append("|---|---:|---:|")
        for seg in annual_with_segments.financials.segments:
            out.append(
                f"| {seg.segment_name} "
                f"| {_fmt_amount(seg.net_sales)} "
                f"| {_fmt_amount(seg.operating_profit)} |"
            )

    return "\n".join(out)


def _fmt_amount(value: float | None) -> str:
    """円単位 float を 「1,234 億円」 等の表記にする。 None は 「—」。"""
    if value is None:
        return "—"
    abs_val = abs(value)
    if abs_val >= 1e12:
        return f"{value / 1e12:,.2f} 兆円"
    if abs_val >= 1e8:
        return f"{value / 1e8:,.0f} 億円"
    if abs_val >= 1e6:
        return f"{value / 1e6:,.0f} 百万円"
    return f"{value:,.0f} 円"


def _document_type_label(doc_type_code: str) -> str:
    mapping = {
        "120": "有価証券報告書",
        "140": "四半期報告書",
        "160": "半期報告書",
        "180": "臨時報告書",
        "130": "訂正届出書",
        "350": "大量保有報告書",
        "360": "変更報告書",
        "490": "公開買付届出書",
    }
    return mapping.get(doc_type_code, f"書類 (code={doc_type_code})")


def _write_mcp_config(workspace_dir: str, proxy_url: str) -> None:
    """Write MCP config for brave-search through proxy."""
    config = {
        "mcpServers": {
            "brave-search": {
                "type": "stdio",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-brave-search"],
                "env": {
                    "BRAVE_API_KEY": os.getenv("BRAVE_API_KEY", ""),
                },
            }
        }
    }
    if proxy_url:
        config = {
            "mcpServers": {
                "brave-search": {
                    "transport": "http",
                    "url": proxy_url,
                }
            }
        }
    mcp_config_path = os.path.join(workspace_dir, ".mcp.json")
    with open(mcp_config_path, "w") as f:
        json.dump(config, f, indent=2)
    logger.debug("MCP config written to %s", mcp_config_path)


@dataclass(frozen=True)
class AnalysisContext:
    """利用者以外の分析 (固定パネル・再実行) の指定 (PROPOSAL-0018 §4.5)。

    - ``capture_snapshot``: この分析の入力を、再実行用に保存する
    - ``replay``: 保存した入力のまま分析し直す (株価・EDINET は取り直さず、検索も使わせない)
    - ``gateway_key``: 予算を分けた gateway のキー (空なら LLM_GATEWAY_KEY)
    - ``as_of``: 過去の日付の分析の基準日 (PROPOSAL-0020 §4.5.1)。株価・EDINET を基準日で区切り、
      今の指標 (yfinance の PER など) と検索は使わない。入力は保存しない
    """

    run_kind: str = "user"
    panel_version: str | None = None
    company_name: str | None = None
    gateway_key: str | None = None
    capture_snapshot: bool = False
    replay: panel_mod.Snapshot | None = None
    as_of: date | None = None


NEWS_TOOL_PREFIX = "mcp__brave-search"


async def run_analysis(
    request: AnalysisRequest, context: AnalysisContext | None = None
) -> AsyncIterator[dict]:
    """Run full stock analysis pipeline.

    Observability: 各ステップで span を作り、`tool_invocation` / `llm_call` /
    `business_event` / `error_event` / `conversation_event` を emit する。
    """
    al = get_analytics_logger()
    cr = get_content_router()
    tracer = get_tracer()

    session_id = f"analysis_{uuid.uuid4().hex[:16]}"
    # gateway に送る ID。Langfuse の session ID になり、reports にも残して採点と突き合わせる
    trace_id = llm_options.new_trace_id()
    query_hash = sha256_prefixed(request.query)

    with tracer.start_as_current_span("agent.run_analysis") as root_span:
        root_span.set_attribute("session.id", session_id)
        root_span.set_attribute("llm.trace_id", trace_id)
        root_span.set_attribute("input.query_hash", query_hash)

        # 開始イベント
        al.emit(
            event_type="conversation_event",
            event_version="1.0.0",
            severity="INFO",
            fields={
                "conversation_phase": "started",
                "agent_id": settings.analytics_service_name,
                "initial_query_hash": query_hash,
            },
            session_id=session_id,
        )

        try:
            async for event in _run_analysis_inner(
                request,
                session_id=session_id,
                trace_id=trace_id,
                al=al,
                cr=cr,
                tracer=tracer,
                context=context or AnalysisContext(),
            ):
                yield event
        except Exception as exc:
            al.emit(
                event_type="error_event",
                event_version="1.0.0",
                severity="ERROR",
                fields={
                    "error_type": type(exc).__name__,
                    "error_message": str(exc)[:1000],
                    "error_category": "internal",
                    "is_retriable": False,
                },
                session_id=session_id,
            )
            al.emit(
                event_type="conversation_event",
                event_version="1.0.0",
                severity="WARN",
                fields={
                    "conversation_phase": "aborted",
                    "agent_id": settings.analytics_service_name,
                    "initial_query_hash": query_hash,
                },
                session_id=session_id,
            )
            await al.flush()
            raise
        else:
            al.emit(
                event_type="conversation_event",
                event_version="1.0.0",
                severity="INFO",
                fields={
                    "conversation_phase": "ended",
                    "agent_id": settings.analytics_service_name,
                    "initial_query_hash": query_hash,
                },
                session_id=session_id,
            )
        finally:
            try:
                await al.flush()
            except Exception:
                logger.exception("analytics flush failed (non-fatal)")


def _build_forecast(ticker: str, ohlcv) -> ForecastResult | None:
    """Best-effort Monte Carlo forecast. Returns None on any failure (skip overlay).

    Kept behind the swappable Forecaster abstraction so the model can be replaced
    without touching the chart or delivery layers.
    """
    try:
        forecaster = MonteCarloForecaster(
            n_paths=settings.forecast_n_paths,
            seed=settings.forecast_seed,
            drift_mode=settings.forecast_drift_mode,
            market=market_for_ticker(ticker),
        )
        return forecaster.forecast(ohlcv, horizon_days=settings.forecast_horizon_days)
    except Exception:  # noqa: BLE001 — 予測失敗で分析全体を落とさない
        logger.exception("Forecast generation failed for %s (continuing without it)", ticker)
        return None


def _build_input_status(
    ohlcv,
    fundamentals,
    *,
    edinet_ok: bool,
    edinet_filings: int,
    tool_calls: dict[str, int],
    tool_errors: dict[str, int] | None = None,
    run_stats: dict | None = None,
) -> dict:
    """入力・出力のドリフトを見るための、分析時点のデータの状態と実行の記録 (PROPOSAL-0018)。

    ``run_stats`` は SDK の ResultMessage から取った処理時間・費用・ターン数・出力トークン数。
    """
    return {
        "base_date": ohlcv[-1].date if ohlcv else None,
        "price_rows": len(ohlcv or []),
        "fundamentals": fundamentals is not None,
        "edinet_ok": edinet_ok,
        "edinet_filings": edinet_filings,
        "tool_calls": dict(sorted(tool_calls.items())),
        "tool_errors": dict(sorted((tool_errors or {}).items())),
        **(run_stats or {}),
    }


def _raise_for_result(result_message) -> None:
    """エラーで終わった ResultMessage を例外にする。本文にはエラー文が入るので、レポートとして残さない。"""
    if not getattr(result_message, "is_error", False):
        return
    errors = getattr(result_message, "errors", None) or []
    detail = str(
        getattr(result_message, "result", None)
        or "; ".join(str(e) for e in errors)
        or getattr(result_message, "subtype", None)
        or "unknown"
    )
    if "budget has been exceeded" in detail.lower():
        raise LLMBudgetExceededError(f"LLM の予算を使い切っています: {detail[:300]}")
    raise AnalysisLLMError(f"LLM がエラーで終わりました: {detail[:300]}")


def _run_stats(result_message) -> dict:
    """ResultMessage から、出力のドリフト検査 (長さ・費用・処理時間) に使う値を取り出す。"""
    usage = getattr(result_message, "usage", None) or {}
    cost = getattr(result_message, "total_cost_usd", None)
    return {
        "duration_ms": getattr(result_message, "duration_ms", None),
        "num_turns": getattr(result_message, "num_turns", None),
        "cost_usd": float(cost) if cost is not None else None,
        "output_tokens": usage.get("output_tokens") if isinstance(usage, dict) else None,
    }


def _build_evaluation(
    report_text: str,
    forecast: ForecastResult | None,
    trace_id: str,
    *,
    ticker: str = "",
    input_status: dict | None = None,
    context: "AnalysisContext | None" = None,
    snapshot_uri: str | None = None,
) -> ReportEvaluation:
    """採点用に、分析時点の判断と予測帯と版を取り出す (PROPOSAL-0014 / 0018)。"""
    ctx = context or AnalysisContext()
    verdict = parse_verdict(report_text)
    short = parse_short_verdict(report_text) if settings.short_verdict_enabled else None
    has_forecast = forecast is not None and bool(forecast.bands) and bool(forecast.dates)
    return ReportEvaluation(
        trace_id=trace_id,
        llm_model=llm_options.model_label(settings),
        stance=verdict.stance if verdict else None,
        confidence=verdict.confidence if verdict else None,
        base_date=forecast.last_date if has_forecast else None,
        base_close=forecast.last_price if has_forecast else None,
        forecast_horizon_days=forecast.horizon_days if has_forecast else None,
        forecast_end_date=forecast.dates[-1] if has_forecast else None,
        forecast_bands=(
            {p: float(path[-1]) for p, path in forecast.bands.items()} if has_forecast else None
        ),
        prompt_version=(
            _prompt_version(
                ticker,
                replay=bool(ctx.replay),
                as_of=ctx.as_of is not None,
                short_verdict=settings.short_verdict_enabled,
            )
            if ticker
            else None
        ),
        code_version=settings.code_version,
        input_status=input_status,
        run_kind=ctx.run_kind,
        panel_version=ctx.panel_version,
        input_snapshot_uri=snapshot_uri,
        stance_5d=short.stance if short else None,
        confidence_5d=short.confidence if short else None,
        as_of=ctx.as_of.isoformat() if ctx.as_of else None,
    )


@dataclass(frozen=True)
class _ResolvedFromSnapshot:
    """再実行では銘柄を解決し直さない (resolve_ticker の結果と同じ形)。"""

    ticker: str
    company_name: str
    confidence: float = 1.0
    source: str = "replay"


def _tool_query(block) -> str:
    raw = getattr(block, "input", None) or {}
    if isinstance(raw, dict):
        return str(raw.get("query") or raw.get("q") or json.dumps(raw, ensure_ascii=False))
    return str(raw)


def _tool_result_text(block) -> str:
    raw = getattr(block, "content", None)
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return "\n".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in raw
        )
    return ""


def _snapshot_id(uri: str) -> str:
    """保存した入力の識別子 ({四半期}:{銘柄})。llm-eval は同じ入力の再実行どうしを比べる。"""
    parts = os.path.normpath(uri).split(os.sep)
    return f"{parts[-3]}:{parts[-2]}" if len(parts) >= 3 else uri


def _capture_snapshot(
    *,
    ticker: str,
    company_name: str,
    ohlcv,
    fundamentals,
    edinet_section: str,
    filings: list[EdinetFilingResult],
    workspace_dir: str,
    edinet_ok: bool,
    news: list[dict[str, str]],
) -> str | None:
    """再実行用に入力を保存する。失敗しても分析は止めない。"""
    try:
        snap = panel_mod.save_snapshot(
            settings.resolved_panel_snapshot_dir,
            ticker=ticker,
            company_name=company_name,
            today=date.today(),
            ohlcv=[row.model_dump(mode="json") for row in ohlcv or []],
            fundamentals=fundamentals.model_dump(mode="json") if fundamentals else None,
            edinet_section=edinet_section,
            edinet_files=[_edinet_text_path(workspace_dir, f) for f in filings],
            edinet_ok=edinet_ok,
            edinet_filings=len(filings),
            news=news,
        )
    except Exception:  # noqa: BLE001
        logger.exception("failed to save the panel snapshot for %s", ticker)
        return None
    return snap.uri


async def _run_analysis_inner(
    request: AnalysisRequest,
    *,
    session_id: str,
    trace_id: str,
    al,
    cr,
    tracer,
    context: AnalysisContext,
) -> AsyncIterator[dict]:
    """run_analysis の本体 (旧実装そのまま + 計装ポイント)。"""
    snap = context.replay
    as_of = context.as_of if snap is None else None
    # Step 1: Resolve ticker (再実行は保存した銘柄のまま)
    if snap is not None:
        resolve_result = _ResolvedFromSnapshot(snap.ticker, snap.company_name)
    else:
        resolve_result = await resolve_ticker(request.query)
    ticker = resolve_result.ticker
    company_name = context.company_name or resolve_result.company_name or request.query

    logger.info(
        "Resolved '%s' -> %s (confidence=%.2f, source=%s, run_kind=%s)",
        request.query, ticker, resolve_result.confidence, resolve_result.source, context.run_kind
    )

    al.emit(
        event_type="business_event",
        event_version="1.0.0",
        severity="INFO",
        fields={
            "business_domain": "stock_analysis",
            "action": "ticker_resolved",
            "resource_type": "ticker",
            "resource_id": ticker,
            "attributes": {
                "company_name": company_name,
                "confidence": resolve_result.confidence,
                "source": resolve_result.source,
            },
        },
        session_id=session_id,
    )

    # Step 2: Fetch data in parallel
    async def _none() -> None:
        return None

    if snap is not None:
        ohlcv = [OHLCVData(**row) for row in snap.ohlcv]
        fundamentals = FundamentalData(**snap.fundamentals) if snap.fundamentals else None
    elif as_of is not None:
        # yfinance の指標 (PER など) は今の値で、基準日の時点のものが取れないので使わない
        ohlcv = await fetch_ohlcv_as_of(ticker, request.period, as_of)
        fundamentals = None
    else:
        ohlcv, fundamentals = await asyncio.gather(
            fetch_ohlcv(ticker, request.period),
            fetch_fundamentals(ticker) if "fundamental" in request.analysis_types else _none(),
        )

    # Step 3: Technical analysis
    technical = None
    if "technical" in request.analysis_types:
        technical = compute_indicators(ohlcv)

    # Step 4: Generate chart (optionally with a Monte Carlo forecast fan overlay).
    # 予測は統計シミュレーションであり投資助言ではない。失敗しても分析全体は止めない。
    forecast = _build_forecast(ticker, ohlcv) if settings.forecast_enabled else None
    chart_path = generate_chart(ticker, ohlcv, settings.charts_dir, forecast=forecast)

    # Step 5: Build report data
    report = AnalysisReport(
        ticker=ticker,
        company_name=company_name,
        generated_at=datetime.now(),
        ohlcv=ohlcv,
        technical=technical,
        fundamental=fundamentals,
        chart_path=chart_path,
    )

    # Step 6: LLM analysis via Claude Agent SDK
    workspace_dir = os.path.join(settings.data_dir, "workspace")
    os.makedirs(workspace_dir, exist_ok=True)
    if as_of is not None:
        # 過去の日付の分析は検索を使わせない (後の日付の記事が混ざるため)。MCP 設定がない作業場所で動かす
        workspace_dir = os.path.join(settings.data_dir, "workspace_asof")
        os.makedirs(workspace_dir, exist_ok=True)
    elif snap is None:
        _write_mcp_config(workspace_dir, settings.mcp_proxy_url)
    else:
        # 再実行は検索を使わせない。Brave Search の MCP 設定がない作業場所で動かす
        workspace_dir = os.path.join(settings.data_dir, "workspace_replay")
        os.makedirs(workspace_dir, exist_ok=True)

    # Step 6.5: EDINET 法定開示書類を取得 (proposal 0006 Phase 1d)。
    # EDINET_ENABLED=false / 未上場 / 米国株 等の場合は空 list 返却で skip。
    edinet_section = ""
    edinet_ok = True
    filings: list[EdinetFilingResult] = []
    if snap is not None:
        edinet_section, edinet_ok = snap.edinet_section, snap.edinet_ok
    else:
        try:
            filings = await (collect_filings(ticker, as_of=as_of) if as_of is not None else collect_filings(ticker))
        except Exception:  # noqa: BLE001 — EDINET 経路の失敗で全体を落とさない
            logger.exception("EDINET collection failed (continuing without EDINET data)")
            filings = []
            edinet_ok = False
        if filings:
            edinet_section, edinet_ok = await asyncio.to_thread(
                _materialize_edinet_filings, filings, workspace_dir
            )
    edinet_filings = snap.edinet_filings if snap is not None else len(filings)

    prompt = _build_analysis_prompt(
        ticker=ticker,
        company_name=company_name,
        ohlcv_summary=_format_ohlcv_summary(ohlcv),
        technical_summary=_format_technical_summary(technical),
        fundamental_summary=_format_fundamental_summary(fundamentals),
        edinet_section=edinet_section,
        forecast_summary=_format_forecast_summary(forecast),
        news_section=panel_mod.format_news_section(snap.news) if snap is not None else "",
        as_of=as_of,
        short_verdict=settings.short_verdict_enabled,
    )

    allowed_tools = ["Read", "Glob", "Grep"]
    disallowed_tools = list(llm_options.DISALLOWED_TOOLS)
    if snap is None and as_of is None:
        allowed_tools.append(f"{NEWS_TOOL_PREFIX}__*")
    else:
        disallowed_tools.append(NEWS_TOOL_PREFIX)
    options = ClaudeAgentOptions(
        model=settings.llm_model,
        permission_mode="bypassPermissions",
        cwd=workspace_dir,
        system_prompt=_SYSTEM_PROMPT,
        env=llm_options.claude_env(settings, trace_id, gateway_key=context.gateway_key),
        settings=llm_options.claude_settings(settings),
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        max_buffer_size=_MAX_BUFFER_BYTES,
        max_budget_usd=settings.analysis_max_budget_usd or None,
    )

    _sentinel = object()
    queue: asyncio.Queue = asyncio.Queue()
    report_text_parts = []
    pending_tool_starts: dict[str, float] = {}  # tool_use_id -> start ts (sec)
    pending_tool_names: dict[str, str] = {}     # tool_use_id -> tool name
    tool_calls: dict[str, int] = {}             # tool name -> 呼び出し回数 (入力のドリフト検査用)
    tool_ids: dict[str, str] = {}               # tool_use_id -> tool name (失敗の集計用)
    tool_errors: dict[str, int] = {}            # tool name -> 失敗した回数
    news_queries: dict[str, str] = {}           # tool_use_id -> 検索語 (再実行用に保存する)
    news_results: list[dict[str, str]] = []
    run_stats: dict = {}
    message_index = 0

    async def _producer() -> None:
        try:
            async for msg in query(prompt=prompt, options=options):
                await queue.put(msg)
        except Exception as exc:
            logger.exception("orchestrator producer error: %s", exc)
            await queue.put(exc)
        finally:
            await queue.put(_sentinel)

    with tracer.start_as_current_span("agent.claude_query") as llm_span:
        llm_span.set_attribute("session.id", session_id)
        task = asyncio.create_task(_producer())

        try:
            while True:
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=_INTER_MESSAGE_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    task.cancel()
                    raise TimeoutError(
                        f"エージェントが{_INTER_MESSAGE_TIMEOUT}秒以上応答しませんでした。"
                    )

                if item is _sentinel:
                    break
                if isinstance(item, Exception):
                    raise item

                # 計装: メッセージを観測
                message_index = _emit_sdk_message_events(
                    item,
                    al=al,
                    cr=cr,
                    session_id=session_id,
                    pending_tool_starts=pending_tool_starts,
                    pending_tool_names=pending_tool_names,
                    message_index=message_index,
                )

                # 既存処理: 本文収集
                msg_type = getattr(item, 'type', None) or item.__class__.__name__
                if hasattr(item, 'content'):
                    for block in (item.content or []):
                        block_cls = block.__class__.__name__
                        if block_cls == "ToolUseBlock":
                            name = getattr(block, "name", None) or "unknown"
                            tool_calls[name] = tool_calls.get(name, 0) + 1
                            tool_ids[getattr(block, "id", "") or ""] = name
                            if context.capture_snapshot and name.startswith(NEWS_TOOL_PREFIX):
                                news_queries[getattr(block, "id", "") or ""] = _tool_query(block)
                        elif block_cls == "ToolResultBlock":
                            use_id = getattr(block, "tool_use_id", "") or ""
                            if getattr(block, "is_error", False):
                                name = tool_ids.get(use_id, "unknown")
                                tool_errors[name] = tool_errors.get(name, 0) + 1
                            elif use_id in news_queries:
                                news_results.append(
                                    {"query": news_queries[use_id], "result": _tool_result_text(block)}
                                )
                        elif hasattr(block, 'text'):
                            report_text_parts.append(block.text)

                yield {"type": msg_type, "data": str(item)}

                # Claude Agent SDK の `ResultMessage` は **query の最終メッセージ**。
                # 通常はその後 `async for msg in query()` の iterator が即終了して
                # 生産者が sentinel を投入するが、 EDINET 経由の大型 prompt + 複数
                # 書類 read の context では SDK 側の subprocess cleanup が遅延し、
                # iterator が closed されず生産者の `query()` が block する事例が
                # 観測された (1 件目 285A.T は正常完了、 2 件目 9616.T 開始時に
                # 顕在化)。 ResultMessage を消費した時点で生産者を撤収させて
                # consumer 側の timeout を回避する。
                if msg_type == "ResultMessage":
                    run_stats = _run_stats(item)
                    task.cancel()
                    _raise_for_result(item)
                    break

        finally:
            if not task.done():
                task.cancel()
            import contextlib
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # Save report
    report.report_text = "\n".join(report_text_parts)
    if not report.report_text.strip():
        raise AnalysisLLMError("LLM が本文を返しませんでした")
    input_status = _build_input_status(
        ohlcv,
        fundamentals,
        edinet_ok=edinet_ok,
        edinet_filings=edinet_filings,
        tool_calls=tool_calls,
        tool_errors=tool_errors,
        run_stats=run_stats,
    )
    snapshot_uri = snap.uri if snap is not None else None
    if context.capture_snapshot and snap is None and as_of is None:
        snapshot_uri = _capture_snapshot(
            ticker=ticker,
            company_name=company_name,
            ohlcv=ohlcv,
            fundamentals=fundamentals,
            edinet_section=edinet_section,
            filings=filings,
            workspace_dir=workspace_dir,
            edinet_ok=edinet_ok,
            news=news_results,
        )
    if snapshot_uri:
        input_status["snapshot_id"] = _snapshot_id(snapshot_uri)
    evaluation = _build_evaluation(
        report.report_text,
        forecast,
        trace_id,
        ticker=ticker,
        input_status=input_status,
        context=context,
        snapshot_uri=snapshot_uri,
    )
    if evaluation.stance is None:
        logger.warning("総合判断を読み取れませんでした ticker=%s trace_id=%s", ticker, trace_id)
    report_id = await save_report(
        ticker=ticker,
        company_name=company_name,
        report_data=report.model_dump(mode="json"),
        evaluation=evaluation,
    )

    al.emit(
        event_type="business_event",
        event_version="1.0.0",
        severity="INFO",
        fields={
            "business_domain": "stock_analysis",
            "action": "report_saved",
            "resource_type": "report",
            "resource_id": str(report_id),
            "attributes": {
                "ticker": ticker,
                "company_name": company_name,
                "report_text_chars": len(report.report_text or ""),
                "trace_id": trace_id,
                "stance": evaluation.stance,
            },
        },
        session_id=session_id,
    )

    yield {
        "type": "report_complete",
        "report_id": report_id,
        "ticker": ticker,
        "company_name": company_name,
        "report": report.model_dump(mode="json"),
    }


# ---------------------------------------------------------------------------
# Claude Agent SDK メッセージ → analytics-platform イベント変換
# ---------------------------------------------------------------------------


def _emit_sdk_message_events(
    item,
    *,
    al,
    cr,
    session_id: str,
    pending_tool_starts: dict[str, float],
    pending_tool_names: dict[str, str],
    message_index: int,
) -> int:
    """SDK メッセージから llm_call / tool_invocation / message を emit。

    戻り値: 更新された message_index。
    """
    cls_name = item.__class__.__name__

    # AssistantMessage: 本文 / ツール呼出 / usage
    if cls_name == "AssistantMessage":
        usage = getattr(item, "usage", None) or {}
        model = getattr(item, "model", "unknown") or "unknown"
        stop_reason = getattr(item, "stop_reason", None)
        # llm_call event (usage が無いと token=0 で記録)
        try:
            al.emit(
                event_type="llm_call",
                event_version="1.0.0",
                severity="INFO",
                fields={
                    "llm_provider": "anthropic",
                    "llm_model": model,
                    "input_tokens": int(usage.get("input_tokens", 0) or 0),
                    "output_tokens": int(usage.get("output_tokens", 0) or 0),
                    "cache_read_tokens": int(
                        usage.get("cache_read_input_tokens", 0) or 0
                    ),
                    "cache_creation_tokens": int(
                        usage.get("cache_creation_input_tokens", 0) or 0
                    ),
                    "stop_reason": stop_reason,
                },
                session_id=session_id,
            )
        except Exception:
            logger.exception("failed to emit llm_call event")

        for block in getattr(item, "content", None) or []:
            block_cls = block.__class__.__name__
            if block_cls == "TextBlock":
                text = getattr(block, "text", "") or ""
                if not text:
                    continue
                msg_id = f"msg_{session_id}_{message_index}"
                stored = cr.route(
                    service_name=settings.analytics_service_name,
                    event_id=msg_id,
                    content=text,
                    mime_type="text/markdown",
                )
                try:
                    al.emit(
                        event_type="message",
                        event_version="1.0.0",
                        severity="INFO",
                        fields={
                            "message_id": msg_id,
                            "message_role": "assistant",
                            "message_index": message_index,
                            **stored.to_fields(),
                        },
                        session_id=session_id,
                    )
                except Exception:
                    logger.exception("failed to emit message event")
                message_index += 1
            elif block_cls == "ToolUseBlock":
                tool_id = getattr(block, "id", None) or ""
                tool_name = getattr(block, "name", "unknown") or "unknown"
                if tool_id:
                    pending_tool_starts[tool_id] = time.monotonic()
                    pending_tool_names[tool_id] = tool_name
            # ToolResultBlock can appear in AssistantMessage.content too
            elif block_cls == "ToolResultBlock":
                _emit_tool_invocation(
                    block,
                    al=al,
                    session_id=session_id,
                    pending_tool_starts=pending_tool_starts,
                    pending_tool_names=pending_tool_names,
                )

    # UserMessage might carry ToolResultBlock for matching tool_use_id
    elif cls_name == "UserMessage":
        content = getattr(item, "content", None)
        if isinstance(content, list):
            for block in content:
                if block.__class__.__name__ == "ToolResultBlock":
                    _emit_tool_invocation(
                        block,
                        al=al,
                        session_id=session_id,
                        pending_tool_starts=pending_tool_starts,
                        pending_tool_names=pending_tool_names,
                    )

    # ResultMessage: 全体集計を business_event として
    elif cls_name == "ResultMessage":
        try:
            al.emit(
                event_type="business_event",
                event_version="1.0.0",
                severity="INFO",
                fields={
                    "business_domain": "stock_analysis",
                    "action": "claude_query_completed",
                    "attributes": {
                        "duration_ms": int(getattr(item, "duration_ms", 0) or 0),
                        "duration_api_ms": int(getattr(item, "duration_api_ms", 0) or 0),
                        "num_turns": int(getattr(item, "num_turns", 0) or 0),
                        "total_cost_usd": float(getattr(item, "total_cost_usd", 0.0) or 0.0),
                        "is_error": bool(getattr(item, "is_error", False)),
                        "stop_reason": getattr(item, "stop_reason", None),
                    },
                },
                session_id=session_id,
            )
        except Exception:
            logger.exception("failed to emit ResultMessage business_event")

    return message_index


def _emit_tool_invocation(
    block,
    *,
    al,
    session_id: str,
    pending_tool_starts: dict[str, float],
    pending_tool_names: dict[str, str],
) -> None:
    tool_use_id = getattr(block, "tool_use_id", None) or ""
    is_error = bool(getattr(block, "is_error", False))
    started = pending_tool_starts.pop(tool_use_id, None)
    name = pending_tool_names.pop(tool_use_id, "unknown")
    duration_ms = int((time.monotonic() - started) * 1000) if started else 0

    raw = getattr(block, "content", None)
    if isinstance(raw, str):
        size = len(raw.encode("utf-8"))
    elif isinstance(raw, list):
        size = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
    else:
        size = 0

    try:
        al.emit(
            event_type="tool_invocation",
            event_version="1.0.0",
            severity="ERROR" if is_error else "INFO",
            fields={
                "tool_name": name,
                "duration_ms": duration_ms,
                "status": "error" if is_error else "success",
                "output_size_bytes": size,
                "retry_count": 0,
            },
            session_id=session_id,
        )
    except Exception:
        logger.exception("failed to emit tool_invocation event")
