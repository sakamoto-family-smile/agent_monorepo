"""質問 1 つに答える。

LLM が道具を選び、結果を文章にする。文章の数字は grounding.py で道具の結果と照らし、
合わなければ書き直させ、それでも合わなければ集計表をそのまま返す。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

import httpx
from llm_client import GatewayError, GatewayToolCall, GatewayToolTurn
from models.db import HouseholdQuestion
from services.analyst.coverage import ImportedDays, load_imported_days
from services.analyst.gateway import ToolLLM
from services.analyst.grounding import find_ungrounded
from services.analyst.prompt import build_system_prompt
from services.analyst.questions import Question
from services.analyst.tools import (
    CLARIFY,
    RECORD,
    ToolContext,
    ToolError,
    ToolResult,
    is_known_tool,
    run_tool,
    tool_schemas,
)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_LLM_CALLS = 6
# この回数を使ったら道具を断る。残りは答えと、数字が合わないときの書き直しに取っておく
_LAST_TOOL_CALL = MAX_LLM_CALLS - 2
MAX_CALLS_PER_TURN = 5
MAX_TOOL_CALLS = 12
MAX_REWRITES = 1
TIME_LIMIT_SEC = 60.0
_MAX_FALLBACK_TABLES = 3
_MAX_CONDITIONS = 3

UNAVAILABLE = (
    "いま質問に答えられません。少し待ってからもう一度送ってください。\n"
    "/summary や /anomalies などのコマンドは使えます。"
)
_ENOUGH = "これ以上は調べられない。ここまでの結果で答える (見つからなければ、見つからないと答える)"
_FALLBACK_HEAD = "文章でうまく説明できなかったので、集計の結果をそのまま送ります。"

Outcome = Literal["answered", "clarified", "table", "unavailable"]


@dataclass(frozen=True)
class Answer:
    outcome: Outcome
    text: str
    footer: str = ""  # 使った期間と条件。会話の履歴には残さない
    choices: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    llm_calls: int = 0
    rejected: int = 0  # 数字が道具の結果と合わず、書き直させた回数
    question: Question | None = None  # 家族に聞くこと。choices はその選択肢

    @property
    def full_text(self) -> str:
        return self._join(self.text, self.footer, self._question_text)

    @property
    def remembered_text(self) -> str:
        """会話の履歴に残す文。"""
        return self._join(self.text, self.question.remembered_text if self.question else "")

    @property
    def _question_text(self) -> str:
        return f"【教えてください】\n{self.question.text}" if self.question else ""

    @staticmethod
    def _join(*parts: str) -> str:
        return "\n\n".join(p for p in parts if p)


@dataclass
class _Run:
    """1 つの質問の途中経過。"""

    messages: list[dict[str, Any]]
    deadline: float
    results: list[ToolResult] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    llm_calls: int = 0
    rejected: int = 0


class _GiveUp(Exception):
    """文章にするのをあきらめ、集計表に切り替える。"""


async def answer_question(
    session: AsyncSession,
    household_id: str,
    *,
    question: str,
    history: list[dict[str, str]],
    llm: ToolLLM,
    today: date,
    asked: HouseholdQuestion | None = None,
) -> Answer:
    imported = await load_imported_days(session, household_id)
    if imported.last_day is None:
        return Answer("answered", "家計データがまだ取り込まれていません。マネーフォワード ME の CSV を送ってください。")
    ctx = ToolContext(
        session=session,
        household_id=household_id,
        today=today,
        imported=imported,
        asked=asked,
        message=question,
    )
    run = _Run(
        messages=[
            {"role": "system", "content": build_system_prompt(today, imported, asked)},
            *history,
            {"role": "user", "content": question},
        ],
        deadline=time.monotonic() + TIME_LIMIT_SEC,
    )
    try:
        return await _converse(ctx, run, llm)
    except _GiveUp as e:
        logger.warning("analyst gave up: %s (llm_calls=%d)", e, run.llm_calls)
        return _fallback(run, imported)


async def _converse(ctx: ToolContext, run: _Run, llm: ToolLLM) -> Answer:
    while run.llm_calls < MAX_LLM_CALLS:
        turn = await _ask(ctx, run, llm)
        if turn.tool_calls:
            run.messages.append(turn.message)
            clarification = await _run_tools(ctx, run, turn.tool_calls)
            if clarification is not None:
                return _finish(
                    run,
                    "clarified",
                    clarification.data["question"],
                    choices=tuple(clarification.data["choices"]),
                )
            continue
        text = strip_markdown(turn.text)
        if not text or turn.stop_reason == "length":
            raise _GiveUp("empty or cut off answer")
        wrong = find_ungrounded(text, [r.data for r in run.results])
        if not wrong:
            return _finish(run, "answered", text, footer=_footer(run, ctx.imported))
        run.rejected += 1
        if run.rejected > MAX_REWRITES:
            raise _GiveUp("ungrounded numbers")
        run.messages += [turn.message, {"role": "user", "content": _rewrite_request(wrong)}]
    raise _GiveUp("too many LLM calls")


async def _ask(ctx: ToolContext, run: _Run, llm: ToolLLM) -> GatewayToolTurn:
    remaining = run.deadline - time.monotonic()
    if remaining <= 0:
        raise _GiveUp("time limit")
    # LLM を待つ間、DB のロックを持たない
    await ctx.session.commit()
    run.llm_calls += 1
    try:
        return await asyncio.wait_for(
            llm.complete_with_tools(
                messages=run.messages, tools=tool_schemas(can_record=_can_record(ctx, run))
            ),
            remaining,
        )
    except (GatewayError, httpx.HTTPError, TimeoutError) as e:
        status = getattr(e, "status_code", None)
        raise _GiveUp(f"{type(e).__name__} status={status}") from None


def _can_record(ctx: ToolContext, run: _Run) -> bool:
    """覚えてよいのは最初の呼び出しだけ。道具の結果にある店名の文に従って覚えさせない。"""
    return ctx.asked is not None and run.llm_calls == 1


async def _run_tools(
    ctx: ToolContext, run: _Run, calls: tuple[GatewayToolCall, ...]
) -> ToolResult | None:
    """道具を順に実行し、呼び出しすべてに結果を付ける (欠けると次の呼び出しが断られる)。

    聞き返す道具が使われたら、その結果を返す。
    """
    # 覚えたことが同じ回の分析に入るよう、先に覚える
    for i, call in enumerate(sorted(calls, key=lambda c: c.name != RECORD)):
        too_many = i >= MAX_CALLS_PER_TURN or len(run.tools) >= MAX_TOOL_CALLS
        if too_many or run.llm_calls > _LAST_TOOL_CALL:
            content: dict[str, Any] = {"error": _ENOUGH}
        elif call.name == RECORD and not _can_record(ctx, run):
            content = {"error": "いまは使えない。ここまでの結果で答える"}
        else:
            run.tools.append(call.name if is_known_tool(call.name) else "unknown")
            try:
                result = await run_tool(ctx, call.name, call.arguments)
            except ToolError as e:
                content = {"error": str(e)}
            else:
                if result.name == CLARIFY:
                    return result
                run.results.append(result)
                content = {"data": result.data}
                if run.llm_calls == _LAST_TOOL_CALL:
                    content["note"] = _ENOUGH
        run.messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(content, ensure_ascii=False),
            }
        )
    return None


def _rewrite_request(wrong: list[str]) -> str:
    return (
        f"次は道具の結果に無い数字か、書いてはいけない連絡先です: {'、'.join(wrong[:10])}\n"
        "必要なら道具を使い、道具の結果にある数字だけで答えを書き直してください。訂正したことには触れないでください。"
    )


def _finish(
    run: _Run, outcome: Outcome, text: str, *, footer: str = "", choices: tuple[str, ...] = ()
) -> Answer:
    question = None
    if outcome in ("answered", "table"):
        question = next((r.question for r in reversed(run.results) if r.question), None)
    return Answer(
        outcome=outcome,
        text=text,
        footer=footer,
        choices=question.choices if question else choices,
        question=question,
        tools=tuple(run.tools),
        llm_calls=run.llm_calls,
        rejected=run.rejected,
    )


def _fallback(run: _Run, imported: ImportedDays) -> Answer:
    tables = list(dict.fromkeys(r.table for r in run.results if r.table))
    if not tables:
        return _finish(run, "unavailable", UNAVAILABLE)
    text = "\n\n".join([_FALLBACK_HEAD, *tables[-_MAX_FALLBACK_TABLES:]])
    return _finish(run, "table", text, footer=f"データ: {imported.last_day} まで")


def _footer(run: _Run, imported: ImportedDays) -> str:
    recorded = [f"覚えたこと\n・{r.recorded}" for r in run.results if r.recorded]
    return "\n\n".join(p for p in (*recorded, _conditions(run, imported)) if p)


def _conditions(run: _Run, imported: ImportedDays) -> str:
    conditions = list(dict.fromkeys(r.condition for r in run.results if r.condition))
    if not conditions:
        return ""
    lines = [f"・{c}" for c in conditions[:_MAX_CONDITIONS]]
    if len(conditions) > _MAX_CONDITIONS:
        lines.append(f"・ほか {len(conditions) - _MAX_CONDITIONS} 件")
    return "\n".join(["調べた条件", *lines, f"データ: {imported.last_day} まで"])


def strip_markdown(text: str) -> str:
    """LINE では記号がそのまま見えてしまうので除く。"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^(\s*)[*-]\s+", r"\1・", text, flags=re.MULTILINE)
    return text.replace("`", "").strip()
