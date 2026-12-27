"""LLM gateway へのつなぎ。ANALYST_ENABLED で、URL とキーがあるときだけ使う。

ANALYST_BACKEND で、Gemini (Vertex AI) と Claude (定額プラン) を切り替える。
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

import config
from llm_client import GatewayLLMClient, GatewayToolTurn
from services.analyst.claude_plan import ClaudePlan
from services.llm_client import _on_call

logger = logging.getLogger(__name__)

GEMINI = "gemini"
CLAUDE = "claude"
# gateway の別名 (llm-gateway/litellm/config.yaml)
_ALIASES = {GEMINI: "household-analyst", CLAUDE: "household-analyst-claude"}
MAX_TOKENS = 4096
# gateway の OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT とそろって初めて、
# 質問と明細が Langfuse に残らなくなる (llm-gateway/README.md)
_HEADERS = {"x-litellm-enable-message-redaction": "true"}


class ToolLLM(Protocol):
    async def complete_with_tools(
        self, *, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> GatewayToolTurn: ...


_override: ToolLLM | ClaudePlan | None = None


def set_analyst_llm(client: ToolLLM | ClaudePlan | None) -> None:
    """テスト用の差し替え。None で既定に戻す。"""
    global _override
    _override = client


def is_misconfigured() -> bool:
    s = config.settings
    if not s.analyst_enabled:
        return False
    if s.analyst_backend not in _ALIASES or not (s.llm_gateway_url and s.llm_gateway_key):
        return True
    return s.analyst_backend == CLAUDE and not s.claude_code_oauth_token


def get_analyst_llm() -> ToolLLM | ClaudePlan | None:
    """質問に答えるクライアント。使わない設定なら None。"""
    s = config.settings
    if not s.analyst_enabled:
        return None
    if _override is not None:
        return _override
    if is_misconfigured():
        return None
    alias = _ALIASES[s.analyst_backend]
    if s.analyst_backend == CLAUDE:
        return ClaudePlan(
            base_url=s.llm_gateway_url,
            gateway_key=s.llm_gateway_key,
            oauth_token=s.claude_code_oauth_token,
            alias=alias,
            on_call=_on_call,
        )
    return GatewayLLMClient(
        base_url=s.llm_gateway_url,
        api_key=s.llm_gateway_key,
        model=alias,
        max_tokens=MAX_TOKENS,
        on_call=_on_call,
        extra_headers=_HEADERS,
        include_error_body=False,
    )
