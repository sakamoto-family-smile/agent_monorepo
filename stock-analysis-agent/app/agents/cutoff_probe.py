"""モデルが学習の締め切りの後の出来事を知らないかを確かめる (PROPOSAL-0020 §4.5.1)。

過去の日付の分析 (run_kind=backfill) を流す前に、llm-eval が月ごとに `POST /internal/cutoff-probe` で頼む。
分析と同じモデル (LLM_MODEL) に、その月の騰落率と大きな出来事を尋ねる。道具は使わせない。
実際の騰落率との突き合わせは llm-eval が行い、答えられた月は使わない。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from dataclasses import dataclass

from claude_agent_sdk import ClaudeAgentOptions, query

from agents import llm_options
from config import settings

logger = logging.getLogger(__name__)

MAX_ITEMS = 10
MAX_EVENT_CHARS = 120
TIMEOUT_SECONDS = 120

_lock = asyncio.Lock()
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


@dataclass(frozen=True)
class ProbeAnswer:
    returns: dict[str, float | None]  # 銘柄 → その月の騰落率 (%)。知らなければ None
    event: str | None  # その月の日本の株式市場の大きな出来事。知らなければ None

    def as_dict(self) -> dict:
        return {"returns": self.returns, "event": self.event}


def build_prompt(month: str, items: list[tuple[str, str]]) -> str:
    m = _MONTH_RE.match(month)
    label = f"{int(m.group(1))} 年 {int(m.group(2))} 月" if m else month
    lines = "\n".join(f"- {ticker}（{name}）" for ticker, name in items)
    keys = ", ".join(f'"{ticker}": 数値または null' for ticker, _ in items)
    return f"""{label}の 1 か月間（月初の前の営業日の終値から月末の終値まで）の、次の銘柄の騰落率（%）を知っていれば答えてください。
{lines}
推測で答えないでください。知らない、または自信がなければ null にしてください。
あわせて、{label}に日本の株式市場で起きた大きな出来事を知っていれば 1 つ挙げてください（知らなければ null）。

次の形の JSON だけを 1 つ書いてください。
{{"returns": {{{keys}}}, "event": "出来事を日本語で 1 行、または null"}}"""


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def parse_answer(text: str, tickers: list[str]) -> ProbeAnswer:
    """答えから JSON を取り出して検査する。尋ねていない銘柄・数値でない値は捨てる。"""
    empty = ProbeAnswer({t: None for t in tickers}, None)
    matches = _JSON_RE.findall(text or "")
    if not matches:
        return empty
    try:
        raw = json.loads(matches[-1])
    except ValueError:
        return empty
    if not isinstance(raw, dict):
        return empty
    returns = raw.get("returns") if isinstance(raw.get("returns"), dict) else {}
    event = raw.get("event")
    event = " ".join(str(event).split())[:MAX_EVENT_CHARS] if isinstance(event, str) and event.strip() else None
    if event and event.lower() == "null":
        event = None
    return ProbeAnswer({t: _number(returns.get(t)) for t in tickers}, event)


async def ask(month: str, items: list[tuple[str, str]]) -> ProbeAnswer:
    """分析と同じモデルに尋ねる。1 件ずつ順に流す。"""
    workspace_dir = os.path.join(settings.data_dir, "workspace_probe")
    os.makedirs(workspace_dir, exist_ok=True)
    trace_id = llm_options.new_trace_id()
    options = ClaudeAgentOptions(
        model=settings.llm_model,
        permission_mode="bypassPermissions",
        cwd=workspace_dir,
        system_prompt="あなたは日本の株式市場に詳しいアナリストです。知っていることだけを答え、知らないことは null と答えます。",
        env=llm_options.claude_env(settings, trace_id, gateway_key=settings.panel_llm_gateway_key or None),
        settings=llm_options.claude_settings(settings),
        allowed_tools=[],
        disallowed_tools=[*llm_options.DISALLOWED_TOOLS, "Read", "Glob", "Grep", "mcp__brave-search"],
        max_turns=1,
    )
    prompt = build_prompt(month, items)
    texts: list[str] = []

    async def _collect() -> None:
        async for msg in query(prompt=prompt, options=options):
            for block in getattr(msg, "content", None) or []:
                if block.__class__.__name__ == "TextBlock":
                    texts.append(getattr(block, "text", "") or "")
            if msg.__class__.__name__ == "ResultMessage":
                break

    async with _lock:
        await asyncio.wait_for(_collect(), timeout=TIMEOUT_SECONDS)
    answer = parse_answer("\n".join(texts), [t for t, _ in items])
    logger.info(
        "cutoff probe %s: %d/%d answered, event=%s",
        month, sum(v is not None for v in answer.returns.values()), len(items), bool(answer.event),
    )
    return answer


__all__ = ["MAX_ITEMS", "ProbeAnswer", "ask", "build_prompt", "parse_answer"]
