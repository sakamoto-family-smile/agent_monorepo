"""classify_intent (intent.py) のテスト。

MockLLMClient で出力を固定し、 parse 経路を deterministic に検証する。
"""

from __future__ import annotations

import pytest
from llm_client import MockLLMClient

from app.graph.agents.intent import classify_intent


async def test_empty_query_is_out_of_scope() -> None:
    assert await classify_intent("", MockLLMClient(fixed_reply="ignored")) == "out_of_scope"


@pytest.mark.parametrize(
    "reply,expected",
    [
        ('{"intent":"rag"}', "rag"),
        ('{"intent":"out_of_scope"}', "out_of_scope"),
        # LLM が ```json ... ``` のように装飾しても拾える
        ('```json\n{"intent":"out_of_scope"}\n```', "out_of_scope"),
        # 読めない・知らない値は検索する側に倒す
        ("これは JSON ではない", "rag"),
        ('{"intent":"invented"}', "rag"),
        ('{"intent":["rag"]}', "rag"),
        ("{intent}", "rag"),
    ],
)
async def test_llm_output(reply: str, expected: str) -> None:
    assert await classify_intent("質問", MockLLMClient(fixed_reply=reply)) == expected


async def test_llm_exception_falls_back_to_rag() -> None:
    class _RaisingLLM:
        async def complete(self, *, system: str, user: str, cache_system: bool = False) -> str:
            raise RuntimeError("vertex outage")

    assert await classify_intent("質問", _RaisingLLM()) == "rag"  # type: ignore[arg-type]
