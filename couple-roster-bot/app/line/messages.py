"""返信のメッセージ (テキスト・名簿のカード・クイックリプライ) の組み立て。"""
from __future__ import annotations

from typing import Any

from app.repositories.entries import Entry

MAX_TEXT = 4900
# Flex の altText は 400 文字まで、クイックリプライのラベルは 20 文字まで、postback の data は 300 文字まで
MAX_ALT_TEXT = 400
MAX_LABEL = 20
MAX_POSTBACK_DATA = 300
MAX_NOTE_IN_CARD = 60

COLOR_MUTED = "#8a8a8a"
COLOR_ACCENT = "#2e7d5b"


def text(body: str, quick_reply: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if len(body) > MAX_TEXT:
        body = body[:MAX_TEXT] + "…"
    msg: dict[str, Any] = {"type": "text", "text": body}
    if quick_reply:
        msg["quickReply"] = {"items": quick_reply}
    return msg


def postback_item(label: str, data: str, display: str | None = None) -> dict[str, Any]:
    if len(data) > MAX_POSTBACK_DATA:
        raise ValueError("postback data is too long")
    action: dict[str, Any] = {"type": "postback", "label": label[:MAX_LABEL], "data": data}
    if display:
        action["displayText"] = display
    return {"type": "action", "action": action}


def message_item(label: str, body: str) -> dict[str, Any]:
    return {"type": "action", "action": {"type": "message", "label": label[:MAX_LABEL], "text": body}}


def _line(value: str, *, size: str = "sm", color: str | None = None, weight: str | None = None) -> dict[str, Any]:
    box: dict[str, Any] = {"type": "text", "text": value, "size": size, "wrap": True}
    if color:
        box["color"] = color
    if weight:
        box["weight"] = weight
    return box


def _tag(entry: Entry) -> str:
    return f"{entry.relation}・{entry.side}" if entry.side else entry.relation


def entry_bubble(entry: Entry) -> dict[str, Any]:
    header: list[dict[str, Any]] = [_line(_tag(entry), size="xs", color=COLOR_ACCENT, weight="bold")]
    header.append(_line(entry.name, size="lg", weight="bold"))
    if entry.kana:
        header.append(_line(entry.kana, size="xs", color=COLOR_MUTED))
    address: list[dict[str, Any]] = []
    if entry.postal_code:
        address.append(_line(f"〒{entry.postal_code}", color=COLOR_MUTED))
    address.append(_line(entry.address1))
    if entry.address2:
        address.append(_line(entry.address2))
    body: list[dict[str, Any]] = [
        {"type": "box", "layout": "vertical", "spacing": "xs", "contents": header},
        {"type": "separator", "margin": "md"},
        {"type": "box", "layout": "vertical", "spacing": "xs", "margin": "md", "contents": address},
    ]
    if entry.note:
        note = entry.note if len(entry.note) <= MAX_NOTE_IN_CARD else entry.note[:MAX_NOTE_IN_CARD] + "…"
        body.append(_line(note, size="xs", color=COLOR_MUTED))
    return {
        "type": "bubble",
        "size": "kilo",
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": body},
    }


def entries_carousel(alt_text: str, items: list[Entry] | tuple[Entry, ...]) -> dict[str, Any]:
    return {
        "type": "flex",
        "altText": alt_text[:MAX_ALT_TEXT],
        "contents": {"type": "carousel", "contents": [entry_bubble(e) for e in items]},
    }
