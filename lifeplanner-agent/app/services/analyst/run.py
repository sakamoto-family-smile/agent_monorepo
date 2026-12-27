"""1 つの質問の途中経過と、どの LLM でも守る決まり (回数・時間の上限、道具の実行、数字の照合)。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from services.analyst.grounding import find_ungrounded
from services.analyst.tools import (
    CLARIFY,
    RECORD,
    ToolContext,
    ToolError,
    ToolResult,
    is_known_tool,
    run_tool,
)

MAX_LLM_CALLS = 6
# この回数を使ったら道具を断る。残りは答えと、数字が合わないときの書き直しに取っておく
LAST_TOOL_CALL = MAX_LLM_CALLS - 2
MAX_TOOL_CALLS = 12
MAX_REWRITES = 1
TIME_LIMIT_SEC = 60.0
ENOUGH = "これ以上は調べられない。ここまでの結果で答える (見つからなければ、見つからないと答える)"


class GiveUp(Exception):
    """文章にするのをあきらめ、集計表に切り替える。"""


@dataclass
class Run:
    deadline: float
    results: list[ToolResult] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    llm_calls: int = 0
    rejected: int = 0

    def remaining(self) -> float:
        """残り時間 (秒)。使い切っていたら GiveUp。"""
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise GiveUp("time limit")
        return seconds


async def call_tool(
    ctx: ToolContext, run: Run, name: str, arguments: str, *, can_record: bool
) -> tuple[dict[str, Any], ToolResult | None]:
    """道具を 1 つ実行し、LLM に返す中身を作る。聞き返す道具なら、その結果も返す。"""
    if len(run.tools) >= MAX_TOOL_CALLS or run.llm_calls > LAST_TOOL_CALL:
        return {"error": ENOUGH}, None
    if name == RECORD and not can_record:
        return {"error": "いまは使えない。ここまでの結果で答える"}, None
    run.tools.append(name if is_known_tool(name) else "unknown")
    try:
        result = await run_tool(ctx, name, arguments)
    except ToolError as e:
        return {"error": str(e)}, None
    if result.name == CLARIFY:
        return {}, result
    run.results.append(result)
    content: dict[str, Any] = {"data": result.data}
    if run.llm_calls == LAST_TOOL_CALL:
        content["note"] = ENOUGH
    return content, None


def check_text(run: Run, text: str) -> str | None:
    """文章の数字を道具の結果と照らす。合わなければ書き直しの頼みを返し、2 度目は GiveUp。"""
    if not text:
        raise GiveUp("empty answer")
    wrong = find_ungrounded(text, [r.data for r in run.results])
    if not wrong:
        return None
    run.rejected += 1
    if run.rejected > MAX_REWRITES:
        raise GiveUp("ungrounded numbers")
    return (
        f"次は道具の結果に無い数字か、書いてはいけない連絡先です: {'、'.join(wrong[:10])}\n"
        "必要なら道具を使い、道具の結果にある数字だけで答えを書き直してください。訂正したことには触れないでください。"
    )


def strip_markdown(text: str) -> str:
    """LINE では記号がそのまま見えてしまうので除く。"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^(\s*)[*-]\s+", r"\1・", text, flags=re.MULTILINE)
    return text.replace("`", "").strip()
