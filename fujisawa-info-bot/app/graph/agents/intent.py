"""Intent 分類 sub-agent。

ユーザー発話 1 件 → `Intent` (rag / out_of_scope)。
LLM 出力 (JSON 1 行) を期待し、 LLM の失敗や parse 失敗時は `rag` にする
(市の質問を断るより、 検索して見つからないと返すほうがよい)。

検索をカテゴリで絞ることはしない。 `pages.category` は URL から付けたもので、
付いていないページや、 質問の分類と食い違うページが多く、 絞ると正解のページが落ちる。
"""

from __future__ import annotations

import json
import logging
import re

from llm_client import LLMClient

from app.graph.state import Intent
from app.skills import load_skill

logger = logging.getLogger(__name__)


async def classify_intent(query: str, llm: LLMClient) -> Intent:
    """発話が公式 HP を検索して答えるものかを決める。"""
    if not query.strip():
        return "out_of_scope"

    try:
        raw = await llm.complete(system=load_skill("scope_check"), user=query)
    except Exception:  # noqa: BLE001 — LLM ベンダ依存例外を握って fallback
        logger.exception("classify_intent: LLM call failed, falling back to rag")
        return "rag"

    intent = _parse_intent(raw)
    if intent is None:
        logger.warning("classify_intent: could not parse LLM output: %r", raw[:200])
        return "rag"
    return intent


def _parse_intent(raw: str) -> Intent | None:
    """LLM 出力から最初の JSON object 1 個を取り出して intent を返す。"""
    # マーカー (```json ... ```) や前置きを含むケースを救済
    match = re.search(r"\{[^{}]*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        intent = json.loads(match.group(0)).get("intent")
    except json.JSONDecodeError:
        return None
    return intent if intent in ("rag", "out_of_scope") else None


__all__ = ["classify_intent"]
