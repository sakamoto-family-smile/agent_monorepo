"""質問 1 つに答える。

LLM が道具を選び、結果を文章にする。文章の数字は grounding.py で道具の結果と照らし、
合わなければ書き直させ、それでも合わなければ集計表をそのまま返す。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import config
import httpx
from llm_client import GatewayError, GatewayToolCall, GatewayToolTurn
from models.db import HouseholdQuestion
from services.analyst import claude_plan
from services.analyst.claude_plan import ClaudePlan
from services.analyst.coverage import ImportedDays, load_imported_days
from services.analyst.gateway import ToolLLM
from services.analyst.prompt import build_system_prompt
from services.analyst.questions import Question
from services.analyst.run import (
    ENOUGH,
    MAX_LLM_CALLS,
    TIME_LIMIT_SEC,
    GiveUp,
    Run,
    call_tool,
    check_text,
    strip_markdown,
)
from services.analyst.tools import RECORD, ToolContext, ToolResult, tool_schemas
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_CALLS_PER_TURN = 5
_MAX_FALLBACK_TABLES = 3
_MAX_CONDITIONS = 3

UNAVAILABLE = (
    "いま質問に答えられません。少し待ってからもう一度送ってください。\n"
    "/summary や /anomalies などのコマンドは使えます。"
)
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


async def answer_question(
    session: AsyncSession,
    household_id: str,
    *,
    question: str,
    history: list[dict[str, str]],
    llm: ToolLLM | ClaudePlan,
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
    run = Run(deadline=time.monotonic() + TIME_LIMIT_SEC)
    system = build_system_prompt(today, imported, asked, bool(config.settings.web_url))
    converse = claude_plan.converse if isinstance(llm, ClaudePlan) else _converse
    try:
        reply = await converse(ctx, run, llm, system=system, history=history)
    except GiveUp as e:
        logger.warning("analyst gave up: %s (llm_calls=%d)", e, run.llm_calls)
        return _fallback(run, imported)
    if isinstance(reply, ToolResult):
        return _finish(run, "clarified", reply.data["question"], choices=tuple(reply.data["choices"]))
    return _finish(run, "answered", reply, footer=_footer(run, imported))


async def _converse(
    ctx: ToolContext, run: Run, llm: ToolLLM, *, system: str, history: list[dict[str, str]]
) -> str | ToolResult:
    """答えの文か、聞き返す道具の結果を返す。"""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        *history,
        {"role": "user", "content": ctx.message},
    ]
    while run.llm_calls < MAX_LLM_CALLS:
        turn = await _ask(ctx, run, llm, messages)
        if turn.tool_calls:
            messages.append(turn.message)
            clarification = await _run_tools(ctx, run, turn.tool_calls, messages)
            if clarification is not None:
                return clarification
            continue
        if turn.stop_reason == "length":
            raise GiveUp("cut off answer")
        text = strip_markdown(turn.text)
        rewrite = check_text(run, text)
        if rewrite is None:
            return text
        messages += [turn.message, {"role": "user", "content": rewrite}]
    raise GiveUp("too many LLM calls")


async def _ask(
    ctx: ToolContext, run: Run, llm: ToolLLM, messages: list[dict[str, Any]]
) -> GatewayToolTurn:
    remaining = run.remaining()
    # LLM を待つ間、DB のロックを持たない
    await ctx.session.commit()
    run.llm_calls += 1
    try:
        return await asyncio.wait_for(
            llm.complete_with_tools(
                messages=messages, tools=tool_schemas(can_record=_can_record(ctx, run))
            ),
            remaining,
        )
    except (GatewayError, httpx.HTTPError, TimeoutError) as e:
        status = getattr(e, "status_code", None)
        raise GiveUp(f"{type(e).__name__} status={status}") from None


def _can_record(ctx: ToolContext, run: Run) -> bool:
    """覚えてよいのは最初の呼び出しだけ。道具の結果にある店名の文に従って覚えさせない。"""
    return ctx.asked is not None and run.llm_calls == 1


async def _run_tools(
    ctx: ToolContext, run: Run, calls: tuple[GatewayToolCall, ...], messages: list[dict[str, Any]]
) -> ToolResult | None:
    """道具を順に実行し、呼び出しすべてに結果を付ける (欠けると次の呼び出しが断られる)。

    聞き返す道具が使われたら、その結果を返す。
    """
    # 覚えたことが同じ回の分析に入るよう、先に覚える
    for i, call in enumerate(sorted(calls, key=lambda c: c.name != RECORD)):
        if i >= MAX_CALLS_PER_TURN:
            content: dict[str, Any] = {"error": ENOUGH}
        else:
            content, clarification = await call_tool(
                ctx, run, call.name, call.arguments, can_record=_can_record(ctx, run)
            )
            if clarification is not None:
                return clarification
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(content, ensure_ascii=False),
            }
        )
    return None


def _finish(
    run: Run, outcome: Outcome, text: str, *, footer: str = "", choices: tuple[str, ...] = ()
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


def _fallback(run: Run, imported: ImportedDays) -> Answer:
    tables = list(dict.fromkeys(r.table for r in run.results if r.table))
    if not tables:
        return _finish(run, "unavailable", UNAVAILABLE)
    text = "\n\n".join([_FALLBACK_HEAD, *tables[-_MAX_FALLBACK_TABLES:]])
    return _finish(run, "table", text, footer=f"データ: {imported.last_day} まで")


def _footer(run: Run, imported: ImportedDays) -> str:
    recorded = [f"覚えたこと\n・{r.recorded}" for r in run.results if r.recorded]
    return "\n\n".join(p for p in (*recorded, _conditions(run, imported)) if p)


def _conditions(run: Run, imported: ImportedDays) -> str:
    conditions = list(dict.fromkeys(r.condition for r in run.results if r.condition))
    if not conditions:
        return ""
    lines = [f"・{c}" for c in conditions[:_MAX_CONDITIONS]]
    if len(conditions) > _MAX_CONDITIONS:
        lines.append(f"・ほか {len(conditions) - _MAX_CONDITIONS} 件")
    return "\n".join(["調べた条件", *lines, f"データ: {imported.last_day} まで"])
