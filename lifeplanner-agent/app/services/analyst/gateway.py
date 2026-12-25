"""LLM gateway へのつなぎ。ANALYST_ENABLED で、URL とキーがあるときだけ使う。"""

from __future__ import annotations

import logging
from typing import Any, Protocol

import config
from llm_client import GatewayLLMClient, GatewayToolTurn
from services.llm_client import _on_call

logger = logging.getLogger(__name__)

MAX_TOKENS = 4096
# gateway の OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT とそろって初めて、
# 質問と明細が Langfuse に残らなくなる (llm-gateway/README.md)
_HEADERS = {"x-litellm-enable-message-redaction": "true"}


class ToolLLM(Protocol):
    async def complete_with_tools(
        self, *, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> GatewayToolTurn: ...


_override: ToolLLM | None = None


def set_analyst_llm(client: ToolLLM | None) -> None:
    """テスト用の差し替え。None で既定に戻す。"""
    global _override
    _override = client


def is_misconfigured() -> bool:
    s = config.settings
    return s.analyst_enabled and not (s.llm_gateway_url and s.llm_gateway_key)


def get_analyst_llm() -> ToolLLM | None:
    """質問に答えるクライアント。使わない設定なら None。"""
    s = config.settings
    if not s.analyst_enabled:
        return None
    if _override is not None:
        return _override
    if is_misconfigured():
        return None
    return GatewayLLMClient(
        base_url=s.llm_gateway_url,
        api_key=s.llm_gateway_key,
        model=s.llm_gateway_model,
        max_tokens=MAX_TOKENS,
        on_call=_on_call,
        extra_headers=_HEADERS,
        include_error_body=False,
    )
