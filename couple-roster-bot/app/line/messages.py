"""返信のメッセージ (テキスト・名簿のカード・クイックリプライ) の組み立て。"""
from __future__ import annotations

from collections.abc import Callable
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
COLOR_WARN = "#9a5b00"
COLOR_DANGER = "#b4361a"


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


def uri_button(label: str, uri: str, style: str = "link") -> dict[str, Any]:
    return {
        "type": "button",
        "style": style,
        "height": "sm",
        "color": COLOR_ACCENT if style == "primary" else None,
        "action": {"type": "uri", "label": label[:MAX_LABEL], "uri": uri},
    }


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def entry_bubble(entry: Entry, edit_url: str | None = None) -> dict[str, Any]:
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
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "kilo",
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": body},
    }
    if edit_url:
        bubble["footer"] = {
            "type": "box",
            "layout": "vertical",
            "contents": [_drop_none(uri_button("編集する", edit_url))],
        }
    return bubble


EditUrl = Callable[[int], str | None]


def _no_edit(_entry_id: int) -> str | None:
    return None


def entries_carousel(
    alt_text: str, items: list[Entry] | tuple[Entry, ...], edit_url: EditUrl = _no_edit
) -> dict[str, Any]:
    return {
        "type": "flex",
        "altText": alt_text[:MAX_ALT_TEXT],
        "contents": {"type": "carousel", "contents": [entry_bubble(e, edit_url(e.id)) for e in items]},
    }


def _person_box(entry: Entry) -> dict[str, Any]:
    lines = [_line(entry.name, weight="bold"), _line(f"{_tag(entry)}・id {entry.id}", size="xxs", color=COLOR_MUTED)]
    if entry.postal_code:
        lines.append(_line(f"〒{entry.postal_code}", size="xs", color=COLOR_MUTED))
    lines.append(_line(entry.address1, size="xs"))
    return {"type": "box", "layout": "vertical", "spacing": "xs", "flex": 1, "contents": lines}


def duplicate_bubble(
    a: Entry, b: Entry, label: str, reasons: tuple[str, ...], edit_url: EditUrl = _no_edit
) -> dict[str, Any]:
    color = COLOR_DANGER if label == "同じ人" else COLOR_WARN
    body = [
        _line(f"{label}（{'・'.join(reasons)}）", size="xs", color=color, weight="bold"),
        {
            "type": "box",
            "layout": "horizontal",
            "spacing": "md",
            "contents": [_person_box(a), {"type": "separator"}, _person_box(b)],
        },
    ]
    bubble: dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": body},
    }
    ua, ub = edit_url(a.id), edit_url(b.id)
    if ua and ub:
        bubble["footer"] = {
            "type": "box",
            "layout": "horizontal",
            "contents": [_drop_none(uri_button("左を開く", ua)), _drop_none(uri_button("右を開く", ub))],
        }
    return bubble
