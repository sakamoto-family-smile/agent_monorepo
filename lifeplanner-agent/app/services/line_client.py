"""LINE Messaging API / Webhook の薄いラッパー。

設計方針:
  - `line-bot-sdk` (v3) の細かい型をルート層に漏らさないため、必要最低限だけを
    `LineBotClient` 経由で公開する
  - テストは `StubLineBotClient` を `set_line_bot_client()` で差し込む
  - `LINE_CHANNEL_SECRET` / `LINE_CHANNEL_ACCESS_TOKEN` が未設定なら
    `build_default_line_bot_client()` は None を返す。ルート側でそれを見て
    503 を返す。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from config import settings

logger = logging.getLogger(__name__)

# LINE の上限
_QUICK_REPLY_MAX = 13
_QUICK_REPLY_LABEL_MAX = 20


# ---------------------------------------------------------------------------
# イベントモデル (SDK 型への依存をルート層に漏らさないための内製 DTO)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LineTextEvent:
    event_type: str  # "text"
    line_user_id: str
    reply_token: str
    text: str
    webhook_event_id: str = ""


@dataclass(frozen=True)
class LineFileEvent:
    event_type: str  # "file"
    line_user_id: str
    reply_token: str
    message_id: str
    file_name: str
    file_size: int
    webhook_event_id: str = ""


@dataclass(frozen=True)
class LineImageEvent:
    event_type: str  # "image"
    line_user_id: str
    reply_token: str
    message_id: str
    webhook_event_id: str = ""


LineEvent = LineTextEvent | LineFileEvent | LineImageEvent


@dataclass(frozen=True)
class LinkButton:
    """押すと URL を開くボタン。"""

    label: str
    url: str


# ---------------------------------------------------------------------------
# クライアント抽象
# ---------------------------------------------------------------------------


class LineBotClient(Protocol):
    """LINE Messaging API 呼出抽象。"""

    def parse_events(self, *, body: bytes, signature: str) -> list[LineEvent]:
        """署名検証 + イベントパース。失敗時は InvalidSignatureError を raise。"""

    async def reply_text(
        self, *, reply_token: str, text: str, quick_replies: tuple[str, ...] = (), link: LinkButton | None = None
    ) -> None:
        """quick_replies は押すとその文を送るボタン。link はその前に並ぶ。"""

    async def reply_flex(
        self, *, reply_token: str, alt_text: str, contents: dict
    ) -> None: ...

    async def push_text(
        self, *, line_user_id: str, text: str, quick_replies: tuple[str, ...] = (), link: LinkButton | None = None
    ) -> None: ...

    async def show_loading(self, *, line_user_id: str, seconds: int) -> None:
        """「入力中」の表示を出す (返事を送ると消える)。"""

    async def get_message_content(self, *, message_id: str) -> bytes: ...

    async def close(self) -> None: ...


# ---------------------------------------------------------------------------
# 例外 (SDK の例外を薄くラップ)
# ---------------------------------------------------------------------------


class InvalidSignatureError(Exception):
    """Webhook 署名検証に失敗した時に投げる。"""


# ---------------------------------------------------------------------------
# 実装: line-bot-sdk v3 ラッパー
# ---------------------------------------------------------------------------


def _trim(text: str) -> str:
    """LINE の文字数上限 (5000) を超えると API エラーになるため念のため切り詰める。"""
    return text if len(text) <= 4900 else text[:4900] + "\n…（以下省略）"


def _text_message(text: str, quick_replies: tuple[str, ...], link: LinkButton | None = None):
    from linebot.v3.messaging import (
        MessageAction,
        QuickReply,
        QuickReplyItem,
        TextMessage,
        URIAction,
    )

    actions = [URIAction(label=link.label[:_QUICK_REPLY_LABEL_MAX], uri=link.url)] if link else []
    actions += [MessageAction(label=q[:_QUICK_REPLY_LABEL_MAX], text=q) for q in quick_replies]
    if not actions:
        return TextMessage(text=_trim(text))
    items = [QuickReplyItem(action=a) for a in actions[:_QUICK_REPLY_MAX]]
    return TextMessage(text=_trim(text), quick_reply=QuickReply(items=items))


class LineBotSdkClient:
    """line-bot-sdk v3 を使った本番実装。"""

    def __init__(self, *, channel_secret: str, channel_access_token: str) -> None:
        # 遅延 import — モジュールロード時に SDK が無くても失敗しないようにする。
        from linebot.v3 import WebhookParser
        from linebot.v3.messaging import (
            AsyncApiClient,
            AsyncMessagingApi,
            AsyncMessagingApiBlob,
            Configuration,
        )

        self._parser = WebhookParser(channel_secret)
        config = Configuration(access_token=channel_access_token)
        self._api_client = AsyncApiClient(config)
        self._messaging = AsyncMessagingApi(self._api_client)
        self._blob = AsyncMessagingApiBlob(self._api_client)

    def parse_events(self, *, body: bytes, signature: str) -> list[LineEvent]:
        from linebot.v3.exceptions import InvalidSignatureError as _SdkInvalidSignature
        from linebot.v3.webhooks import (
            FileMessageContent,
            ImageMessageContent,
            MessageEvent,
            TextMessageContent,
            UserSource,
        )

        try:
            raw_events = self._parser.parse(body.decode("utf-8"), signature)
        except (_SdkInvalidSignature, UnicodeDecodeError) as e:
            raise InvalidSignatureError(str(e)) from e

        result: list[LineEvent] = []
        for ev in raw_events:
            if not isinstance(ev, MessageEvent):
                continue
            # 家計の話がほかの人に見えないよう、1 対 1 のトークだけを扱う
            # (グループ・ルームは userId が付いていてもスキップ)
            if not isinstance(ev.source, UserSource) or not ev.source.user_id:
                continue
            user_id = ev.source.user_id
            reply_token = getattr(ev, "reply_token", "") or ""
            msg = ev.message
            if isinstance(msg, TextMessageContent):
                result.append(
                    LineTextEvent(
                        event_type="text",
                        line_user_id=user_id,
                        reply_token=reply_token,
                        text=msg.text or "",
                        webhook_event_id=ev.webhook_event_id or "",
                    )
                )
            elif isinstance(msg, FileMessageContent):
                result.append(
                    LineFileEvent(
                        event_type="file",
                        line_user_id=user_id,
                        reply_token=reply_token,
                        message_id=msg.id,
                        file_name=msg.file_name or "unnamed",
                        file_size=int(msg.file_size or 0),
                        webhook_event_id=ev.webhook_event_id or "",
                    )
                )
            elif isinstance(msg, ImageMessageContent) and msg.content_provider.type == "line":
                result.append(
                    LineImageEvent(
                        event_type="image",
                        line_user_id=user_id,
                        reply_token=reply_token,
                        message_id=msg.id,
                        webhook_event_id=ev.webhook_event_id or "",
                    )
                )
            # スタンプ等は無視
        return result

    async def reply_text(
        self, *, reply_token: str, text: str, quick_replies: tuple[str, ...] = (), link: LinkButton | None = None
    ) -> None:
        from linebot.v3.messaging import ReplyMessageRequest

        if not reply_token:
            # push API 相当に切り替える余地はあるが、MVP は reply のみ
            logger.warning("reply_text called without reply_token; skipping")
            return
        await self._messaging.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[_text_message(text, quick_replies, link)],
            )
        )

    async def reply_flex(
        self, *, reply_token: str, alt_text: str, contents: dict
    ) -> None:
        from linebot.v3.messaging import (
            FlexContainer,
            FlexMessage,
            ReplyMessageRequest,
        )

        if not reply_token:
            logger.warning("reply_flex called without reply_token; skipping")
            return
        # alt_text は通知表示や非対応クライアントで使われる。上限 400 文字。
        safe_alt = alt_text[:400] or "(no alt)"
        container = FlexContainer.from_dict(contents)
        await self._messaging.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[FlexMessage(alt_text=safe_alt, contents=container)],
            )
        )

    async def push_text(
        self, *, line_user_id: str, text: str, quick_replies: tuple[str, ...] = (), link: LinkButton | None = None
    ) -> None:
        from linebot.v3.messaging import PushMessageRequest

        await self._messaging.push_message(
            PushMessageRequest(to=line_user_id, messages=[_text_message(text, quick_replies, link)])
        )

    async def show_loading(self, *, line_user_id: str, seconds: int) -> None:
        from linebot.v3.messaging import ShowLoadingAnimationRequest

        await self._messaging.show_loading_animation(
            ShowLoadingAnimationRequest(chat_id=line_user_id, loading_seconds=seconds)
        )

    async def get_message_content(self, *, message_id: str) -> bytes:
        # AsyncMessagingApiBlob.get_message_content は bytearray を返す
        data = await self._blob.get_message_content(message_id=message_id)
        return bytes(data)

    async def close(self) -> None:
        await self._api_client.close()


# ---------------------------------------------------------------------------
# DI ファクトリ
# ---------------------------------------------------------------------------


_default_client: LineBotClient | None = None
_build_attempted: bool = False


def build_default_line_bot_client() -> LineBotClient | None:
    """config から実クライアントを構築。認証情報が無ければ None。"""
    if not settings.line_channel_secret or not settings.line_channel_access_token:
        logger.warning(
            "LINE_CHANNEL_SECRET or LINE_CHANNEL_ACCESS_TOKEN not set; "
            "LINE webhook will respond 503"
        )
        return None
    return LineBotSdkClient(
        channel_secret=settings.line_channel_secret,
        channel_access_token=settings.line_channel_access_token,
    )


def get_line_bot_client() -> LineBotClient | None:
    global _default_client, _build_attempted
    if _default_client is None and not _build_attempted:
        _default_client = build_default_line_bot_client()
        _build_attempted = True
    return _default_client


def set_line_bot_client(client: LineBotClient | None) -> None:
    """テスト・起動時差し替え用 setter。"""
    global _default_client, _build_attempted
    _default_client = client
    _build_attempted = client is not None
