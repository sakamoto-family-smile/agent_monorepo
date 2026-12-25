"""LLM gateway (LiteLLM Proxy、PROPOSAL-0014) の OpenAI 互換 API を呼ぶクライアント。

`POST {base_url}/v1/chat/completions` を httpx で直接呼ぶ (httpx は anthropic SDK の依存で入っている)。
model には gateway の別名 (例: `fujisawa-answer`) を渡し、実際のモデルと Vertex AI などの認証は
gateway 側に置く。api_key は LiteLLM のバーチャルキー。

cache_system 引数は受け取るが no-op (Gemini と同じ扱い。向き先のモデルは gateway の設定で替わるため)。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from ._emit import safe_emit
from .types import ChatMessage, LLMUsage, OnCallCallback

_DEFAULT_TIMEOUT_SEC = 60.0
_ERROR_BODY_LIMIT = 500


class GatewayError(RuntimeError):
    """gateway が 2xx 以外を返した、または応答の形が想定外。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class GatewayResponse:
    """`on_call` に渡す応答。`usage` / `stop_reason` は analytics の読み方に合わせてある。"""

    text: str
    usage: LLMUsage
    stop_reason: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GatewayToolCall:
    """道具の呼び出し 1 つ。`arguments` は LLM が書いた JSON の文字列のまま (検証は呼び出し側)。"""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class GatewayToolTurn:
    """道具付きの呼び出し 1 回の結果。

    `message` は受け取った assistant のメッセージそのもの。続きを送るときは、変えずに履歴へ足す
    (Gemini の thought signature が入っていて、欠けると断られる)。
    """

    message: dict[str, Any]
    text: str
    tool_calls: tuple[GatewayToolCall, ...]
    usage: LLMUsage
    stop_reason: str | None = None


class GatewayLLMClient:
    """LLM gateway 経由のクライアント (`LLMClient` Protocol 準拠)。

    Example:
        client = GatewayLLMClient(
            base_url="http://litellm:4000",
            api_key=os.environ["LLM_GATEWAY_KEY"],
            model="fujisawa-answer",
            max_tokens=1024,
        )
        text = await client.complete(system="あなたは...", user="質問")
    """

    _PROVIDER = "llm_gateway"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        max_tokens: int,
        temperature: float | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SEC,
        on_call: OnCallCallback | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        extra_headers: dict[str, str] | None = None,
        include_error_body: bool = True,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        if not api_key:
            raise ValueError("api_key is required")
        self._url = base_url.rstrip("/") + "/v1/chat/completions"
        self._api_key = api_key
        self._model = model
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._timeout = timeout
        self._on_call = on_call
        self._transport = transport  # テストで httpx.MockTransport を渡す
        self._extra_headers = dict(extra_headers or {})
        # 応答の本文には送った内容が入りうる。個人の情報を送るときは False にする
        self._include_error_body = include_error_body

    async def complete(
        self,
        *,
        system: str,
        user: str,
        cache_system: bool = False,
        temperature: float | None = None,
    ) -> str:
        text, _ = await self.complete_with_usage(
            system=system,
            user=user,
            cache_system=cache_system,
            temperature=temperature,
        )
        return text

    async def complete_messages(
        self,
        *,
        system: str,
        messages: list[ChatMessage],
        cache_system: bool = False,
        temperature: float | None = None,
    ) -> str:
        text, _ = await self._complete_messages_with_usage(
            system=system,
            messages=messages,
            temperature=temperature,
        )
        return text

    async def complete_with_usage(
        self,
        *,
        system: str,
        user: str,
        cache_system: bool = False,
        temperature: float | None = None,
    ) -> tuple[str, LLMUsage]:
        """`complete` と同じだが (text, LLMUsage) を返す。"""
        return await self._complete_messages_with_usage(
            system=system,
            messages=[{"role": "user", "content": user}],
            temperature=temperature,
        )

    async def _complete_messages_with_usage(
        self,
        *,
        system: str,
        messages: list[ChatMessage],
        temperature: float | None,
    ) -> tuple[str, LLMUsage]:
        body = _build_body(
            model=self._model,
            system=system,
            messages=messages,
            max_tokens=self._max_tokens,
            temperature=temperature if temperature is not None else self._temperature,
        )
        resp = await self._call(body)
        return resp.text, resp.usage

    async def complete_with_tools(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> GatewayToolTurn:
        """OpenAI 形式の履歴と道具の定義を送り、1 回分の応答を返す (道具の実行と繰り返しは呼び出し側)。"""
        body: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "tools": tools,
            "max_tokens": self._max_tokens,
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        resp = await self._call(body)
        message = resp.raw["choices"][0].get("message") or {}
        return GatewayToolTurn(
            message=message,
            text=resp.text,
            tool_calls=_parse_tool_calls(message),
            usage=resp.usage,
            stop_reason=resp.stop_reason,
        )

    async def _call(self, body: dict[str, Any]) -> GatewayResponse:
        started = time.monotonic()
        try:
            data = await self._post(body)
            resp = _parse_response(data, model=self._model)
        except Exception as e:
            safe_emit(
                self._on_call,
                provider=self._PROVIDER,
                model=self._model,
                resp=None,
                started=started,
                error=e,
            )
            raise
        safe_emit(
            self._on_call,
            provider=self._PROVIDER,
            model=self._model,
            resp=resp,
            started=started,
            error=None,
        )
        return resp

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            r = await client.post(
                self._url,
                json=body,
                headers={**self._extra_headers, "Authorization": f"Bearer {self._api_key}"},
            )
        if r.status_code >= 400:
            detail = f": {r.text[:_ERROR_BODY_LIMIT]}" if self._include_error_body else ""
            raise GatewayError(
                f"LLM gateway returned {r.status_code}{detail}",
                status_code=r.status_code,
            )
        try:
            data = r.json()
        except ValueError as err:
            raise GatewayError("LLM gateway returned non-JSON response") from err
        if not isinstance(data, dict):
            raise GatewayError("LLM gateway returned unexpected JSON")
        return data


def _build_body(
    *,
    model: str,
    system: str,
    messages: list[ChatMessage],
    max_tokens: int,
    temperature: float | None,
) -> dict[str, Any]:
    out_messages: list[dict[str, str]] = []
    if system:
        out_messages.append({"role": "system", "content": system})
    out_messages.extend({"role": m["role"], "content": m["content"]} for m in messages)
    body: dict[str, Any] = {
        "model": model,
        "messages": out_messages,
        "max_tokens": max_tokens,
    }
    if temperature is not None:
        body["temperature"] = temperature
    return body


def _parse_response(data: dict[str, Any], *, model: str) -> GatewayResponse:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise GatewayError("LLM gateway response has no choices")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    usage_raw = data.get("usage") or {}
    usage = LLMUsage(
        model=model,
        input_tokens=int(usage_raw.get("prompt_tokens", 0) or 0),
        output_tokens=int(usage_raw.get("completion_tokens", 0) or 0),
    )
    return GatewayResponse(
        text=(content or "").strip(),
        usage=usage,
        stop_reason=first.get("finish_reason"),
        raw=data,
    )


def _parse_tool_calls(message: dict[str, Any]) -> tuple[GatewayToolCall, ...]:
    calls = message.get("tool_calls") or []
    try:
        return tuple(
            GatewayToolCall(
                id=c["id"],
                name=c["function"]["name"],
                arguments=c["function"].get("arguments") or "{}",
            )
            for c in calls
        )
    except (KeyError, TypeError, AttributeError) as err:
        raise GatewayError("LLM gateway returned malformed tool_calls") from err


__all__ = [
    "GatewayError",
    "GatewayLLMClient",
    "GatewayResponse",
    "GatewayToolCall",
    "GatewayToolTurn",
]
