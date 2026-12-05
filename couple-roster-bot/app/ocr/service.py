"""写真 → 読み取り → 下書き → push (PROPOSAL-0021 §4.6)。webhook がレスポンスを返したあとに動かす。

1. LINE から写真を取り出す (メモリの中だけ。ファイルにも DB にも残さない)
2. 縮めて EXIF を落とし、Claude に読ませる
3. 読み取った人を下書き (ocr_drafts) に入れ、フォームのリンクを push で送る
   フォームで間柄を選び、中身を確かめて保存したときに初めて名簿に入る (重複の判定もそこで働く)

ログには件数と失敗の種類だけを出す (名前・住所は出さない)。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.deps import Deps
from app.line.api import ContentTooLarge, LineApiError
from app.line.messages import text, uri_button
from app.ocr import store
from app.ocr.image import MAX_BYTES, ImageError, prepare_image
from app.ocr.reader import OcrError, Person

logger = logging.getLogger(__name__)

MESSAGE_ID_RE = re.compile(r"^\d{1,32}$")
# Flex のボタンは 1 通に数個まで。読み取りは最大 5 人
MAX_BUTTONS = 5

READING = "📷 写真を読み取っています。30 秒ほどで、確認用のフォームのリンクを送ります。"
NOT_ENABLED = "写真からの読み取りは設定されていません（OCR_ENABLED）。登録は「登録」からフォームで行えます。"
FAILED = "⚠️ 写真を読み取れませんでした。少し待ってからもう一度送るか、「登録」からフォームで入れてください。"
NOT_IMAGE = "⚠️ 写真として読めませんでした。年賀状・封筒・名刺の写真を送ってください。"
TOO_LARGE = "⚠️ 写真が大きすぎます。普通の画質で送り直してください。"
NOTHING = (
    "写真から名前と住所を見つけられませんでした。\n"
    "文字が大きく写るように撮り直すか、「登録」からフォームで入れてください。"
)


def result_messages(draft_id: int, people: tuple[Person, ...], form_url: str | None) -> list[dict[str, Any]]:
    if not people:
        return [text(NOTHING)]
    names = "\n".join(f"・{p.label}" for p in people)
    body = (
        f"📷 写真から {len(people)} 人を読み取りました。\n{names}\n\n"
        "まだ名簿には入っていません。フォームで間柄を選び、読み違いがないか確かめてから保存してください"
        "（24 時間有効）。"
    )
    if form_url is None:
        return [text(body + "\n（LIFF_ID が未設定のため、フォームを開けません）")]
    buttons = [
        {k: v for k, v in uri_button(p.label, f"{form_url}?ocr={draft_id}&p={i}", style="primary" if i == 0 else "link").items() if v is not None}
        for i, p in enumerate(people[:MAX_BUTTONS])
    ]
    return [
        text(body),
        {
            "type": "flex",
            "altText": "読み取った人をフォームで確かめる",
            "contents": {
                "type": "bubble",
                "size": "kilo",
                "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": buttons},
            },
        },
    ]


async def _read(deps: Deps, user_id: str, message_id: str) -> list[dict[str, Any]]:
    if deps.ocr is None:
        return [text(NOT_ENABLED)]
    if not MESSAGE_ID_RE.match(message_id):
        logger.warning("ocr: unexpected message id")
        return [text(FAILED)]
    try:
        raw = await deps.line.get_content(message_id, MAX_BYTES)
        image = await asyncio.to_thread(prepare_image, raw)
        del raw
        result = await deps.ocr.read(image)
    except ContentTooLarge:
        return [text(TOO_LARGE)]
    except ImageError as e:
        logger.info("ocr: not an image (%s)", e)
        return [text(NOT_IMAGE)]
    except LineApiError as e:
        logger.warning("ocr: content download failed (status=%s)", e.status)
        return [text(FAILED)]
    except OcrError as e:
        logger.warning("ocr: read failed (%s)", e)
        return [text(FAILED)]

    def save() -> int:
        with deps.engine.begin() as conn:
            return store.save(conn, result.people, user_id, deps.clock())

    draft_id = await asyncio.to_thread(save)
    logger.info("ocr: draft=%d people=%d", draft_id, len(result.people))
    return result_messages(draft_id, result.people, deps.settings.liff_url())


async def read_photo(deps: Deps, user_id: str, message_id: str) -> None:
    """読み取って、結果を送った本人に push する。どこで失敗しても例外を外に出さない。"""
    try:
        messages = await _read(deps, user_id, message_id)
    except Exception:
        logger.exception("ocr: unexpected failure")
        messages = [text(FAILED)]
    try:
        await deps.line.push(user_id, messages)
    except Exception:
        logger.exception("ocr: push failed")
