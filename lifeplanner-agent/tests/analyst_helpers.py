"""家計の質問 (services/analyst/) のテストで使う、架空の明細と LLM のスタブ。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

from llm_client import GatewayToolCall, GatewayToolTurn, LLMUsage
from models.db import Household, ImportBatch, Transaction
from repositories.import_batch import APPLIED

HOUSEHOLD = "test-household"
TODAY = date(2026, 12, 26)


def tx(day: str, store: str, amount: int, category: str = "食費", sub: str = "食料品", **extra: Any) -> Transaction:
    return Transaction(
        household_id=extra.pop("household_id", HOUSEHOLD),
        source_id=extra.pop("source_id", f"{day}-{store}-{amount}"),
        date=date.fromisoformat(day),
        content=store,
        amount=amount,
        account="秘密の口座",
        memo="秘密のメモ",
        category=category,
        subcategory=sub,
        canonical_category=extra.pop("canonical_category", "food"),
        expense_type=extra.pop("expense_type", "variable"),
        is_transfer=extra.pop("is_transfer", False),
        is_target=extra.pop("is_target", True),
        **extra,
    )


def batch(start: str, end: str, created: datetime | None = None) -> ImportBatch:
    return ImportBatch(
        household_id=HOUSEHOLD,
        file_sha256=f"{start}{end}",
        archive_name="x.csv",
        row_count=1,
        status=APPLIED,
        period_from=date.fromisoformat(start),
        period_to=date.fromisoformat(end),
        created_at=created or datetime(2026, 12, 20, 3, 0, tzinfo=UTC),
    )


async def seed(session, *rows) -> None:
    if await session.get(Household, HOUSEHOLD) is None:
        session.add(Household(id=HOUSEHOLD, name="テスト"))
        await session.flush()
    session.add_all(rows)
    await session.commit()


def says(text: str, stop_reason: str = "stop") -> GatewayToolTurn:
    return GatewayToolTurn(
        message={"role": "assistant", "content": text},
        text=text,
        tool_calls=(),
        usage=LLMUsage(model="m", input_tokens=1, output_tokens=1),
        stop_reason=stop_reason,
    )


def calls(*items: tuple[str, dict[str, Any]]) -> GatewayToolTurn:
    tool_calls = tuple(
        GatewayToolCall(id=f"c{i}", name=name, arguments=json.dumps(args)) for i, (name, args) in enumerate(items)
    )
    return GatewayToolTurn(
        message={"role": "assistant", "tool_calls": [{"id": c.id} for c in tool_calls]},
        text="",
        tool_calls=tool_calls,
        usage=LLMUsage(model="m", input_tokens=1, output_tokens=1),
        stop_reason="tool_calls",
    )


class ScriptedLLM:
    """決めた応答を順に返し、受け取った履歴を残す。例外を入れるとそれを投げる。"""

    def __init__(self, *turns: GatewayToolTurn | Exception) -> None:
        self.turns = list(turns)
        self.requests: list[list[dict[str, Any]]] = []

    async def complete_with_tools(self, *, messages, tools):
        self.requests.append([dict(m) for m in messages])
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn
