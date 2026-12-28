"""定額プランの Claude に、家計の道具を使わせて答えさせる (PROPOSAL-0022)。

定額プランのトークンを送れるのは Claude Code の CLI だけなので、claude-agent-sdk で 1 問につき
CLI を 1 つ動かす。道具のやり取りは CLI が進め、道具の実行と数字の照合はこのプロセスで行う。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SdkMcpTool,
    create_sdk_mcp_server,
)
from llm_client import OnCallCallback
from services.analyst.run import (
    ENOUGH,
    MAX_LLM_CALLS,
    GiveUp,
    Run,
    call_tool,
    check_text,
    strip_markdown,
)
from services.analyst.tools import RECORD, ToolContext, ToolResult, tool_schemas

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"
_SERVER = "household"
WORK_DIR = "/tmp"  # nosec B108  コンテナで書けるのは /data と /tmp だけ。秘密は置かない
# CLI 1 つで数百 MB 使うので、同時に動かす数を絞る (待つ時間も制限時間に入る)
CLI_SLOTS = asyncio.Semaphore(2)


@dataclass(frozen=True)
class ClaudePlan:
    base_url: str
    gateway_key: str = field(repr=False)
    oauth_token: str = field(repr=False)
    alias: str
    on_call: OnCallCallback | None = None


class _Tools:
    """CLI から呼ばれる道具。SDK は受信とは別のタスクで呼ぶので、1 つずつ実行する。"""

    def __init__(self, ctx: ToolContext, run: Run) -> None:
        self._ctx, self._run = ctx, run
        self._lock = asyncio.Lock()
        self._closed = False
        self._has_read = False
        self.clarification: ToolResult | None = None
        self.error: Exception | None = None

    def for_sdk(self) -> list[SdkMcpTool[Any]]:
        schemas = [t["function"] for t in tool_schemas(can_record=self._ctx.asked is not None)]
        return [
            SdkMcpTool(
                name=s["name"],
                description=s["description"],
                input_schema=s["parameters"],
                handler=self._handler(s["name"]),
            )
            for s in schemas
        ]

    def _handler(self, name: str):
        async def handle(arguments: dict[str, Any]) -> dict[str, Any]:
            # 時間切れで SDK に取り消されても、DB の処理は途中で切らない (close で終わりを待つ)
            content = await asyncio.shield(self._call(name, arguments))
            return {"content": [{"type": "text", "text": json.dumps(content, ensure_ascii=False)}]}

        return handle

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            if self._closed or self.clarification or self.error:
                return {"error": ENOUGH}
            # 覚えてよいのは、まだ何も調べていない間だけ。道具の結果にある店名の文に従って覚えさせない
            can_record = self._ctx.asked is not None and not self._has_read
            self._has_read = self._has_read or name != RECORD
            try:
                content, self.clarification = await call_tool(
                    self._ctx, self._run, name, json.dumps(arguments), can_record=can_record
                )
                # LLM を待つ間、DB のロックを持たない
                await self._ctx.session.commit()
            except Exception as e:  # LLM には中身を見せず、converse で投げ直す
                self.error = e
                return {"error": ENOUGH}
            return content

    async def close(self) -> None:
        """実行中の道具が終わるのを待ち、以後は受け付けない。"""
        async with self._lock:
            self._closed = True


async def converse(
    ctx: ToolContext, run: Run, llm: ClaudePlan, *, system: str, history: list[dict[str, str]]
) -> str | ToolResult:
    """答えの文か、聞き返す道具の結果を返す。"""
    await ctx.session.commit()
    tools = _Tools(ctx, run)
    options = _options(llm, tools, system)
    try:
        async with asyncio.timeout(run.remaining()), CLI_SLOTS, ClaudeSDKClient(options) as client:
            return await _talk(client, run, tools, llm, _prompt(ctx.message, history))
    except GiveUp:
        raise
    except Exception as e:  # SDK は素の Exception も投げる。文には送った内容が入りうるので型だけ残す
        if tools.error is None:
            raise GiveUp(type(e).__name__) from None
    finally:
        await tools.close()
    raise tools.error


async def _talk(
    client: ClaudeSDKClient, run: Run, tools: _Tools, llm: ClaudePlan, prompt: str
) -> str | ToolResult:
    while True:
        await client.query(prompt)
        result = await _receive(client, run, tools, llm)
        if isinstance(result, ToolResult):
            return result
        text = strip_markdown(result.result or "")
        rewrite = check_text(run, text)
        if rewrite is None:
            return text
        prompt = rewrite


async def _receive(
    client: ClaudeSDKClient, run: Run, tools: _Tools, llm: ClaudePlan
) -> ResultMessage | ToolResult:
    started = time.monotonic()
    seen: set[str | None] = set()
    async for message in client.receive_response():
        if tools.error is not None:
            raise tools.error
        if tools.clarification is not None:
            return tools.clarification
        if isinstance(message, AssistantMessage) and message.message_id not in seen:
            # 1 回の応答が、中身ごとに分かれて届く
            seen.add(message.message_id)
            run.llm_calls += 1
            if run.llm_calls > MAX_LLM_CALLS:
                raise GiveUp("too many LLM calls")
        if isinstance(message, ResultMessage):
            report_usage(llm, message, started)
            if message.is_error or message.subtype != "success":
                raise GiveUp(f"claude {message.subtype} status={message.api_error_status}")
            if message.stop_reason == "max_tokens":
                raise GiveUp("cut off answer")
            return message
    raise GiveUp("no result")


def report_usage(llm: ClaudePlan, result: ResultMessage, started: float) -> None:
    if llm.on_call is None:
        return
    try:
        llm.on_call(
            {
                "provider": "claude-plan",
                "model": llm.alias,
                "resp": SimpleNamespace(
                    usage=SimpleNamespace(**(result.usage or {})), stop_reason=result.stop_reason
                ),
                "latency_ms": int((time.monotonic() - started) * 1000),
                "error": None,
            }
        )
    except Exception:
        logger.exception("failed to report the LLM call (non-fatal)")


def _prompt(question: str, history: list[dict[str, str]]) -> str:
    """CLI には過去の会話を渡す口が無いので、1 つの文にまとめる。"""
    if not history:
        return question
    past = json.dumps(history, ensure_ascii=False)
    return f"これまでの会話 (JSON。user は家族、assistant はあなた):\n{past}\n\n今の発言:\n{question}"


def _options(llm: ClaudePlan, tools: _Tools, system: str) -> ClaudeAgentOptions:
    sdk_tools = tools.for_sdk()
    return ClaudeAgentOptions(
        system_prompt=system,
        model=MODEL,
        effort="low",
        max_turns=MAX_LLM_CALLS,
        # 組み込みの道具 (ファイル・シェルなど) は渡さず、家計の道具だけを許す
        tools=[],
        mcp_servers={_SERVER: create_sdk_mcp_server(_SERVER, tools=sdk_tools)},
        allowed_tools=[f"mcp__{_SERVER}__{t.name}" for t in sdk_tools],
        strict_mcp_config=True,
        setting_sources=[],
        # 無いと CLI が 1 本目を 400 で失敗して送り直す
        settings=model_settings(llm),
        env=cli_env(llm),
        cwd=WORK_DIR,
        # 質問と明細をディスクに残さない
        extra_args={"no-session-persistence": None},
    )


def model_settings(llm: ClaudePlan) -> str:
    return json.dumps({"modelOverrides": {MODEL: llm.alias}})


def cli_env(llm: ClaudePlan) -> dict[str, str]:
    return {
        "HOME": WORK_DIR,
        # 値があると、定額プランのトークンの代わりに送られる
        "ANTHROPIC_API_KEY": "",
        "CLAUDE_CODE_OAUTH_TOKEN": llm.oauth_token,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        # 既定の 10 回だと、利用枠を使い切ったときに制限時間いっぱい待たせる
        "CLAUDE_CODE_MAX_RETRIES": "2",
        "ANTHROPIC_BASE_URL": llm.base_url,
        "ANTHROPIC_CUSTOM_HEADERS": "\n".join(
            (
                f"x-litellm-api-key: Bearer {llm.gateway_key}",
                f"x-litellm-trace-id: {uuid.uuid4().hex}",
                "x-litellm-enable-message-redaction: true",
            )
        ),
    }
