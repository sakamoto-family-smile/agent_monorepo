"""Flex Message JSON の生成。

SDK 依存のない純関数で Flex JSON (dict) を返す:
  - `funds_ranking_carousel`: `/api/funds/recommend` のレスポンスを LINE 上で見せる
  - `screener_ranking_carousel`: `/api/screen` の上位銘柄一覧
  - `analysis_summary_bubble`: 個別株分析結果の本文

LINE の上限:
  - carousel は最大 12 bubble (実用上 10 以下が安全)
  - 1 text component は 2000 文字まで
  - alt_text は 400 文字まで
"""

from __future__ import annotations

from typing import Any

_HEADER_COLOR_PRIMARY = "#1E40AF"
_HEADER_COLOR_ACCENT = "#0F766E"
_SUBTLE_COLOR = "#6B7280"

_MAX_RANK_BUBBLES = 10
_MAX_RATIONALE_LINES = 4
_MAX_NARRATIVE_CHARS = 1800


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 投資信託レコメンド (funds)
# ---------------------------------------------------------------------------


def _fund_bubble(candidate: dict[str, Any]) -> dict:
    """1 ファンド分の bubble。candidate は FundCandidate.model_dump()。"""
    rank = candidate.get("rank", 0)
    ticker = candidate.get("ticker", "?")
    name = candidate.get("name") or ticker
    score = candidate.get("score", 0)
    ret_h = candidate.get("return_horizon_pct")
    vol = candidate.get("volatility_pct")
    dd = candidate.get("max_drawdown_pct")

    metric_lines: list[str] = []
    if ret_h is not None:
        metric_lines.append(f"期間リターン: {ret_h:+.1f}%")
    if vol is not None:
        metric_lines.append(f"年率σ: {vol:.1f}%")
    if dd is not None:
        metric_lines.append(f"最大DD: {dd:.1f}%")

    rationale = list(candidate.get("rationale", []) or [])[:_MAX_RATIONALE_LINES]

    body_contents: list[dict] = [
        {
            "type": "text",
            "text": f"#{rank} {ticker}",
            "weight": "bold",
            "size": "lg",
            "color": _HEADER_COLOR_PRIMARY,
        },
        {
            "type": "text",
            "text": _truncate(name, 60),
            "size": "sm",
            "color": _SUBTLE_COLOR,
            "wrap": True,
        },
        {
            "type": "separator",
            "margin": "md",
        },
        {
            "type": "text",
            "text": f"スコア: {score}",
            "weight": "bold",
            "margin": "md",
        },
    ]
    if metric_lines:
        body_contents.append(
            {
                "type": "text",
                "text": "\n".join(metric_lines),
                "size": "xs",
                "color": "#444444",
                "wrap": True,
                "margin": "sm",
            }
        )
    if rationale:
        body_contents.append(
            {
                "type": "text",
                "text": "\n".join(f"• {_truncate(r, 80)}" for r in rationale),
                "size": "xs",
                "wrap": True,
                "margin": "md",
            }
        )

    return {
        "type": "bubble",
        "size": "kilo",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": body_contents,
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": _HEADER_COLOR_PRIMARY,
                    "height": "sm",
                    "action": {
                        "type": "message",
                        "label": "詳細分析",
                        "text": f"分析 {ticker}",
                    },
                }
            ],
        },
    }


def funds_ranking_carousel(candidates: list[dict[str, Any]]) -> dict:
    """投資信託ランキングを carousel として返す。"""
    limited = candidates[:_MAX_RANK_BUBBLES]
    return {
        "type": "carousel",
        "contents": [_fund_bubble(c) for c in limited],
    }


# ---------------------------------------------------------------------------
# 短期上昇候補スクリーナー (screener)
# ---------------------------------------------------------------------------


def _screener_bubble(candidate: dict[str, Any]) -> dict:
    rank = candidate.get("rank", 0)
    ticker = candidate.get("ticker", "?")
    score = candidate.get("score", 0)
    rsi = candidate.get("rsi_14")
    spike = candidate.get("volume_spike")
    chg = candidate.get("price_change_pct")
    signals = list(candidate.get("signals", []) or [])[:4]

    metric_lines: list[str] = []
    if rsi is not None:
        metric_lines.append(f"RSI: {rsi:.1f}")
    if spike is not None:
        metric_lines.append(f"出来高: x{spike:.1f}")
    if chg is not None:
        metric_lines.append(f"5日: {chg:+.1f}%")

    body_contents: list[dict] = [
        {
            "type": "text",
            "text": f"#{rank} {ticker}",
            "weight": "bold",
            "size": "lg",
            "color": _HEADER_COLOR_ACCENT,
        },
        {
            "type": "text",
            "text": f"スコア: {score}",
            "weight": "bold",
            "margin": "md",
        },
    ]
    if metric_lines:
        body_contents.append(
            {
                "type": "text",
                "text": " / ".join(metric_lines),
                "size": "xs",
                "color": "#444444",
                "wrap": True,
                "margin": "sm",
            }
        )
    if signals:
        body_contents.append(
            {
                "type": "text",
                "text": "\n".join(f"• {_truncate(s, 80)}" for s in signals),
                "size": "xs",
                "wrap": True,
                "margin": "md",
            }
        )

    return {
        "type": "bubble",
        "size": "kilo",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": body_contents,
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": _HEADER_COLOR_ACCENT,
                    "height": "sm",
                    "action": {
                        "type": "message",
                        "label": "詳細分析",
                        "text": f"分析 {ticker}",
                    },
                }
            ],
        },
    }


def screener_ranking_carousel(candidates: list[dict[str, Any]]) -> dict:
    limited = candidates[:_MAX_RANK_BUBBLES]
    return {
        "type": "carousel",
        "contents": [_screener_bubble(c) for c in limited],
    }


# ---------------------------------------------------------------------------
# 個別株分析サマリ (analyze)
# ---------------------------------------------------------------------------


def analysis_summary_bubble(
    *,
    ticker: str,
    company_name: str | None,
    body_text: str,
    report_url: str | None = None,
    md_url: str | None = None,
) -> dict:
    """個別株分析の要約 bubble。

    - `report_url`: HTML 版全文の閲覧 URL → footer に「📖 全文を読む」ボタン
    - `md_url`: 生 Markdown の DL URL → footer に「📄 .md を保存」ボタン (secondary)
    どちらも None なら footer なし (PROPOSAL-0011 §4.3)。
    """
    title = company_name or ticker
    bubble: dict = {
        "type": "bubble",
        "size": "giga",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": _HEADER_COLOR_PRIMARY,
            "paddingAll": "16px",
            "contents": [
                {
                    "type": "text",
                    "text": _truncate(f"{title} ({ticker}) 分析", 60),
                    "color": "#FFFFFF",
                    "weight": "bold",
                    "size": "md",
                    "wrap": True,
                }
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "text",
                    "text": _truncate(body_text, _MAX_NARRATIVE_CHARS),
                    "wrap": True,
                    "size": "sm",
                }
            ],
        },
    }
    buttons: list[dict] = []
    if report_url:
        buttons.append(
            {
                "type": "button",
                "style": "primary",
                "color": _HEADER_COLOR_PRIMARY,
                "height": "sm",
                "action": {
                    "type": "uri",
                    "label": "📖 全文を読む",
                    "uri": report_url,
                },
            }
        )
    if md_url:
        buttons.append(
            {
                "type": "button",
                "style": "secondary",
                "height": "sm",
                "action": {
                    "type": "uri",
                    "label": "📄 .md を保存",
                    "uri": md_url,
                },
            }
        )
    if buttons:
        bubble["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": buttons,
        }
    return bubble


# ---------------------------------------------------------------------------
# 銘柄候補の選択 (曖昧な企業名入力時)
# ---------------------------------------------------------------------------

_MAX_CANDIDATE_BUTTONS = 5


def ticker_candidates_bubble(
    *, query: str, candidates: list, command: str = "分析"
) -> dict:
    """曖昧な企業名に対する候補選択 bubble。

    candidates は `TickerCandidate` (ticker/name/exchange) の list。各ボタンは
    message action で `<command> <ticker>` を送る (既定 `分析`。PROPOSAL-0012 では
    `追加` を渡してマイリスト登録に再利用する)。
    """
    buttons: list[dict] = []
    for c in candidates[:_MAX_CANDIDATE_BUTTONS]:
        label_parts = [c.name or c.ticker]
        if c.name:
            label_parts.append(f"({c.ticker})")
        label = _truncate(" ".join(label_parts), 40)
        buttons.append(
            {
                "type": "button",
                "style": "secondary",
                "height": "sm",
                "action": {
                    "type": "message",
                    "label": label,
                    "text": f"{command} {c.ticker}",
                },
            }
        )
    return {
        "type": "bubble",
        "size": "kilo",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                {
                    "type": "text",
                    "text": _truncate(f"「{query}」の候補が複数あります", 60),
                    "weight": "bold",
                    "wrap": True,
                },
                {
                    "type": "text",
                    "text": "銘柄を選んでください:",
                    "size": "sm",
                    "color": _SUBTLE_COLOR,
                },
                *buttons,
            ],
        },
    }


def watchlist_bubble(*, items: list[dict]) -> dict:
    """マイリスト一覧 bubble (PROPOSAL-0012)。

    items は `{ticker, name}` の list。各銘柄に「分析 / 削除」、下部に
    「スクリーニング」ボタンを置く (いずれも message action でテキストコマンド送信)。
    """
    rows: list[dict] = []
    for it in items[:_MAX_RANK_BUBBLES]:
        ticker = it.get("ticker", "?")
        name = it.get("name") or ticker
        rows.append(
            {
                "type": "box",
                "layout": "horizontal",
                "alignItems": "center",
                "margin": "md",
                "contents": [
                    {
                        "type": "text",
                        "text": _truncate(f"{name}\n{ticker}", 40),
                        "size": "sm",
                        "wrap": True,
                        "flex": 4,
                    },
                    {
                        "type": "button",
                        "style": "primary",
                        "color": _HEADER_COLOR_PRIMARY,
                        "height": "sm",
                        "flex": 2,
                        "action": {
                            "type": "message",
                            "label": "分析",
                            "text": f"分析 {ticker}",
                        },
                    },
                    {
                        "type": "button",
                        "style": "secondary",
                        "height": "sm",
                        "flex": 2,
                        "action": {
                            "type": "message",
                            "label": "削除",
                            "text": f"削除 {ticker}",
                        },
                    },
                ],
            }
        )

    body_contents: list[dict] = [
        {
            "type": "text",
            "text": f"📋 マイリスト ({len(items)}件)",
            "weight": "bold",
            "size": "lg",
            "color": _HEADER_COLOR_PRIMARY,
        },
        {"type": "separator", "margin": "md"},
        *rows,
    ]
    return {
        "type": "bubble",
        "size": "giga",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": body_contents,
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": _HEADER_COLOR_ACCENT,
                    "height": "sm",
                    "action": {
                        "type": "message",
                        "label": "🔍 マイリストをスクリーニング",
                        "text": "スクリーニング マイ",
                    },
                }
            ],
        },
    }


# ---------------------------------------------------------------------------
# 多段の絞り込み (PROPOSAL-0020 PR6): 保存した段 1 の点数 / 今週の注目銘柄
# ---------------------------------------------------------------------------


def _text(text: str, **kw: Any) -> dict:
    return {"type": "text", "text": text, "wrap": True, **kw}


def _note_bubble(title: str, text: str) -> dict:
    """carousel の最後に付ける注意書き。"""
    return {
        "type": "bubble",
        "size": "kilo",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                _text(title, weight="bold", size="sm"),
                _text(_truncate(text, 600), size="xs", color=_SUBTLE_COLOR),
            ],
        },
    }


def _analyze_button(ticker: str, label: str = "詳細分析") -> dict:
    return {
        "type": "button",
        "style": "primary",
        "color": _HEADER_COLOR_ACCENT,
        "height": "sm",
        "action": {"type": "message", "label": label, "text": f"分析 {ticker}"},
    }


def stored_screen_carousel(screen: Any, *, title: str) -> dict:
    """保存した段 1 の点数 (agents.screening.delivery.StoredScreen) の carousel。最後に注意書き。"""
    from agents.screening.delivery import SCREEN_DISCLAIMER, rank_phrase

    bubbles = []
    for item in list(screen.items)[: _MAX_RANK_BUBBLES]:
        body: list[dict] = [
            _text(
                f"#{item.rank} {item.ticker}" if item.rank is not None else item.ticker,
                weight="bold", size="lg", color=_HEADER_COLOR_ACCENT,
            ),
        ]
        if item.name:
            body.append(_text(_truncate(item.name, 40), size="sm", weight="bold"))
        body.append(_text(rank_phrase(item), size="xs", color="#444444", margin="sm"))
        if item.highlights:
            body.append(_text("\n".join(f"• {h}" for h in item.highlights), size="xs", margin="md"))
        bubbles.append(
            {
                "type": "bubble",
                "size": "kilo",
                "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": body},
                "footer": {"type": "box", "layout": "vertical", "contents": [_analyze_button(item.ticker)]},
            }
        )
    note = f"基準日 {screen.base_date}、{screen.n_scored} 銘柄に点数。\n"
    if getattr(screen, "missing", ()):
        note += "対象外: " + ", ".join(screen.missing) + "\n"
    bubbles.append(_note_bubble(title, note + SCREEN_DISCLAIMER))
    return {"type": "carousel", "contents": bubbles}


def weekly_picks_carousel(picks: Any, *, report_urls: dict[str, str | None]) -> dict:
    """今週の注目銘柄 (agents.screening.delivery.WeeklyPicks) の carousel。最後に注意書き。"""
    from agents.screening.delivery import PICKS_DISCLAIMER

    bubbles = []
    for i, p in enumerate(list(picks.picks)[: _MAX_RANK_BUBBLES], start=1):
        label = f"{p.name} ({p.ticker})" if p.name else p.ticker
        body: list[dict] = [
            _text(f"{i}. {_truncate(label, 40)}", weight="bold", size="md", color=_HEADER_COLOR_PRIMARY),
            _text(p.verdict or "判断なし", size="sm", weight="bold", margin="sm"),
        ]
        reasons = [*p.highlights, *([_truncate(p.stage2_reason, 120)] if p.stage2_reason else [])]
        if reasons:
            body.append(_text("選ばれた理由", size="xs", color=_SUBTLE_COLOR, margin="md"))
            body.append(_text("\n".join(f"• {r}" for r in reasons), size="xs"))
        buttons: list[dict] = []
        url = report_urls.get(p.ticker)
        if url:
            buttons.append(
                {
                    "type": "button",
                    "style": "primary",
                    "color": _HEADER_COLOR_PRIMARY,
                    "height": "sm",
                    "action": {"type": "uri", "label": "📖 レポートを読む", "uri": url},
                }
            )
        bubbles.append(
            {
                "type": "bubble",
                "size": "kilo",
                "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": body},
                **({"footer": {"type": "box", "layout": "vertical", "contents": buttons}} if buttons else {}),
            }
        )
    bubbles.append(_note_bubble(f"今週の注目銘柄 (基準日 {picks.base_date})", PICKS_DISCLAIMER))
    return {"type": "carousel", "contents": bubbles}
