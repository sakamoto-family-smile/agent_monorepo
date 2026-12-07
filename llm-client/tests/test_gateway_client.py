"""GatewayLLMClient のテスト (HTTP は httpx.MockTransport で差し替える)。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from llm_client import GatewayError, GatewayLLMClient, LLMUsage


def _ok_body(text: str = "回答です", *, prompt: int = 12, completion: int = 5) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "fujisawa-answer",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion},
    }


def _client(
    handler: Any,
    *,
    on_call: Any = None,
    temperature: float | None = None,
) -> GatewayLLMClient:
    return GatewayLLMClient(
        base_url="http://litellm:4000/",
        api_key="sk-virtual",
        model="fujisawa-answer",
        max_tokens=256,
        temperature=temperature,
        on_call=on_call,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_complete_posts_openai_chat_request_and_returns_text():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok_body("  回答です \n"))

    out = await _client(handler).complete(system="あなたは案内係", user="ゴミの日は?")

    assert out == "回答です"
    req = seen[0]
    assert str(req.url) == "http://litellm:4000/v1/chat/completions"
    assert req.headers["Authorization"] == "Bearer sk-virtual"
    body = json.loads(req.content)
    assert body == {
        "model": "fujisawa-answer",
        "messages": [
            {"role": "system", "content": "あなたは案内係"},
            {"role": "user", "content": "ゴミの日は?"},
        ],
        "max_tokens": 256,
    }


@pytest.mark.asyncio
async def test_complete_messages_forwards_history_and_omits_empty_system():
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_ok_body())

    await _client(handler).complete_messages(
        system="",
        messages=[
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ],
        cache_system=True,
    )

    assert bodies[0]["messages"] == [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
    ]


@pytest.mark.asyncio
async def test_temperature_call_argument_overrides_default():
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_ok_body())

    client = _client(handler, temperature=0.2)
    await client.complete(system="s", user="u")
    await client.complete(system="s", user="u", temperature=0.7)

    assert bodies[0]["temperature"] == 0.2
    assert bodies[1]["temperature"] == 0.7


@pytest.mark.asyncio
async def test_complete_with_usage_returns_token_counts():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body(prompt=30, completion=7))

    text, usage = await _client(handler).complete_with_usage(system="s", user="u")

    assert text == "回答です"
    assert usage == LLMUsage(model="fujisawa-answer", input_tokens=30, output_tokens=7)


@pytest.mark.asyncio
async def test_null_content_returns_empty_string():
    def handler(request: httpx.Request) -> httpx.Response:
        body = _ok_body()
        body["choices"][0]["message"]["content"] = None
        return httpx.Response(200, json=body)

    assert await _client(handler).complete(system="s", user="u") == ""


@pytest.mark.asyncio
async def test_http_error_raises_gateway_error_with_status_and_emits_on_call():
    events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid key"}})

    with pytest.raises(GatewayError, match="401") as exc_info:
        await _client(handler, on_call=events.append).complete(system="s", user="u")

    assert exc_info.value.status_code == 401
    assert "sk-virtual" not in str(exc_info.value)
    assert len(events) == 1
    assert events[0]["provider"] == "llm_gateway"
    assert events[0]["resp"] is None
    assert isinstance(events[0]["error"], GatewayError)


@pytest.mark.asyncio
async def test_response_without_choices_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    with pytest.raises(GatewayError, match="no choices"):
        await _client(handler).complete(system="s", user="u")


@pytest.mark.asyncio
async def test_on_call_success_event_is_readable_by_analytics_helper():
    """analytics.make_analytics_on_call が resp.usage / stop_reason を読める。"""
    from llm_client.analytics import make_analytics_on_call

    emitted: list[dict[str, Any]] = []

    class StubLogger:
        def emit(self, **kwargs: Any) -> str:
            emitted.append(kwargs)
            return "id"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body(prompt=11, completion=3))

    client = _client(handler, on_call=make_analytics_on_call(lambda: StubLogger()))
    await client.complete(system="s", user="u")

    fields = emitted[0]["fields"]
    assert fields["llm_provider"] == "llm_gateway"
    assert fields["llm_model"] == "fujisawa-answer"
    assert fields["input_tokens"] == 11
    assert fields["output_tokens"] == 3
    assert fields["stop_reason"] == "stop"


def test_constructor_requires_base_url_and_api_key():
    with pytest.raises(ValueError, match="base_url"):
        GatewayLLMClient(base_url="", api_key="k", model="m", max_tokens=1)
    with pytest.raises(ValueError, match="api_key"):
        GatewayLLMClient(base_url="http://x", api_key="", model="m", max_tokens=1)
