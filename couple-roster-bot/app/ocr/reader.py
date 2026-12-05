"""写真から名前・住所を読み取る (PROPOSAL-0021 §4.6)。

Claude (claude-agent-sdk に同梱の CLI) に画像を 1 枚渡し、決めた JSON の形で返させる。
ツールは何も使わせない。llm-gateway を使うときは専用のバーチャルキーで予算の上限を付け、
gateway の記録 (Langfuse) には本文を残さないようヘッダで頼む。

読み取った結果は下書きで、必ず人がフォームで確かめてから保存する (ここでは名簿を変えない)。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.config import Settings
from app.ocr.image import MEDIA_TYPE

logger = logging.getLogger(__name__)

MAX_PEOPLE = 5
MAX_TEXT = 200
# 読み取りに使うのは結果の JSON を返すための数ターンだけ
MAX_TURNS = 4
# 同時に動かす CLI は 1 つ (Mac mini のメモリを食わない)
MAX_CONCURRENT = 1

ROLES = ("sender", "recipient", "card", "unknown")
ROLE_LABEL = {"sender": "差出人", "recipient": "宛先", "card": "名刺", "unknown": ""}
FIELDS = ("name", "kana", "postal_code", "address1", "address2", "note")

SYSTEM_PROMPT = """あなたは日本の年賀状・はがき・封筒・名刺の写真から、人の名前と住所を書き写す係です。
- 写真に書かれている文字だけを書き写す。推測で補わない。読めない部分は空にする
- 郵便番号は 7 桁の数字 (ハイフンありでもよい)。〒 は付けない
- address1 は都道府県から番地まで、address2 は建物名・部屋番号
- 漢数字の番地 (一丁目二番三号) はそのまま書き写してよい
- name は 1 人分の氏名 (姓と名の間に半角スペース)。連名 (同じ姓の家族など) は joint_names に「花子・一郎」のように書く
- kana はふりがなが書いてあるときだけ (ひらがな)
- 名刺なら role は card、会社名・部署は organization に書く
- はがき・封筒なら、宛先 (表の大きな字) は recipient、差出人 (左下・裏面) は sender
- 名前と住所が 1 つも読めなければ people は空にする
"""

USER_PROMPT = "この写真の人の名前と住所を書き写してください。"

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "people": {
            "type": "array",
            "maxItems": MAX_PEOPLE,
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": list(ROLES)},
                    "name": {"type": "string"},
                    "kana": {"type": "string"},
                    "joint_names": {"type": "string"},
                    "organization": {"type": "string"},
                    "postal_code": {"type": "string"},
                    "address1": {"type": "string"},
                    "address2": {"type": "string"},
                },
                "required": ["role", "name", "address1"],
            },
        }
    },
    "required": ["people"],
}


class OcrError(Exception):
    """読み取りに失敗した (LLM の呼び出し・時間切れ・返答の形)。理由の文字列に個人情報を入れない。"""


@dataclass(frozen=True)
class Person:
    """フォームに入れる下書き 1 人分。値はまだ検証していない (保存のときに domain で検証する)。"""

    role: str = "unknown"
    name: str = ""
    kana: str = ""
    postal_code: str = ""
    address1: str = ""
    address2: str = ""
    note: str = ""

    def to_json(self) -> dict[str, str]:
        return {"role": self.role, **{f: getattr(self, f) for f in FIELDS}}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Person:
        role = data.get("role")
        return cls(
            role=role if role in ROLES else "unknown",
            **{f: _clean(data.get(f)) for f in FIELDS},
        )

    @property
    def label(self) -> str:
        role = ROLE_LABEL.get(self.role, "")
        return f"{self.name or '（名前なし）'}" + (f"（{role}）" if role else "")


@dataclass(frozen=True)
class OcrResult:
    people: tuple[Person, ...] = field(default_factory=tuple)


class CardReader(Protocol):
    async def read(self, image: bytes) -> OcrResult: ...


def _clean(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_TEXT]


def _note(item: Mapping[str, Any]) -> str:
    parts = []
    if joint := _clean(item.get("joint_names")):
        parts.append(f"連名: {joint}")
    if org := _clean(item.get("organization")):
        parts.append(org)
    return " / ".join(parts)[:MAX_TEXT]


# 差出人 → 名刺 → 不明 → 宛先 の順に並べる (宛先は多くの場合、自分たち)
_ROLE_ORDER = {"sender": 0, "card": 1, "unknown": 2, "recipient": 3}


def parse_output(data: Any) -> OcrResult:
    """LLM の返した JSON → OcrResult。形が違えば OcrError。名前も住所も無い人は捨てる。"""
    if not isinstance(data, Mapping) or not isinstance(data.get("people"), list):
        raise OcrError("unexpected output shape")
    people: list[Person] = []
    for item in data["people"][:MAX_PEOPLE]:
        if not isinstance(item, Mapping):
            continue
        person = Person.from_json({**item, "note": _note(item)})
        if person.name or person.address1:
            people.append(person)
    people.sort(key=lambda p: _ROLE_ORDER.get(p.role, 2))
    return OcrResult(people=tuple(people))


def claude_env(settings: Settings) -> dict[str, str]:
    """CLI に渡す環境変数。ANTHROPIC_API_KEY は空にする (定額プランのトークンの代わりに送られるため)。"""
    env = {
        # コンテナは任意の uid で動くので、書ける HOME を渡す (秘密の保存先ではない)
        "HOME": "/tmp",  # nosec B108
        "ANTHROPIC_API_KEY": "",
        "CLAUDE_CODE_OAUTH_TOKEN": os.getenv("CLAUDE_CODE_OAUTH_TOKEN", ""),
    }
    if settings.llm_gateway_url:
        if not settings.llm_gateway_key:
            raise OcrError("LLM_GATEWAY_KEY is required with LLM_GATEWAY_URL")
        env["ANTHROPIC_BASE_URL"] = settings.llm_gateway_url
        env["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(
            (
                f"x-litellm-api-key: Bearer {settings.llm_gateway_key}",
                f"x-litellm-trace-id: {uuid.uuid4().hex}",
                # 写真と読み取った名前・住所を Langfuse に残さない
                "x-litellm-enable-message-redaction: true",
                "x-litellm-disable-callbacks: langfuse_otel",
            )
        )
    return env


def claude_settings(settings: Settings) -> str | None:
    """gateway のときはモデル名を別名に対応付ける (無いと CLI が 1 本目を 400 で失敗して送り直す)。"""
    if not settings.llm_gateway_url:
        return None
    return json.dumps({"modelOverrides": {settings.ocr_model: settings.ocr_gateway_model}})


def user_message(image: bytes) -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": MEDIA_TYPE, "data": base64.b64encode(image).decode()},
                },
                {"type": "text", "text": USER_PROMPT},
            ],
        },
        "parent_tool_use_id": None,
    }


class ClaudeCardReader:
    """claude-agent-sdk で読み取る。テストでは CardReader を満たす偽物を使う。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = asyncio.Semaphore(MAX_CONCURRENT)

    async def read(self, image: bytes) -> OcrResult:
        async with self._lock:
            try:
                return await asyncio.wait_for(self._query(image), timeout=self._settings.ocr_timeout_seconds)
            except TimeoutError as e:
                raise OcrError("timeout") from e

    async def _query(self, image: bytes) -> OcrResult:
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKError, ResultMessage, query

        options = ClaudeAgentOptions(
            system_prompt=SYSTEM_PROMPT,
            model=self._settings.ocr_model,
            tools=[],
            max_turns=MAX_TURNS,
            output_format={"type": "json_schema", "schema": OUTPUT_SCHEMA},
            env=claude_env(self._settings),
            settings=claude_settings(self._settings),
            setting_sources=[],
            cwd="/tmp",  # nosec B108
        )

        async def prompt() -> AsyncIterator[dict[str, Any]]:
            yield user_message(image)

        result: ResultMessage | None = None
        try:
            async for msg in query(prompt=prompt(), options=options):
                if isinstance(msg, ResultMessage):
                    result = msg
        except ClaudeSDKError as e:
            raise OcrError(f"sdk error: {type(e).__name__}") from e
        if result is None or result.is_error:
            raise OcrError(f"no result (subtype={getattr(result, 'subtype', None)})")
        logger.info(
            "ocr done turns=%s cost_usd=%s",
            result.num_turns,
            f"{result.total_cost_usd:.4f}" if result.total_cost_usd is not None else "?",
        )
        output = result.structured_output
        if output is None and result.result:
            try:
                output = json.loads(result.result)
            except json.JSONDecodeError as e:
                raise OcrError("output is not json") from e
        return parse_output(output)
