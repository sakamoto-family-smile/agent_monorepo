"""EDINET の PDF を、エージェントが必要な所だけ読めるテキストにする。

PDF のまま Read に渡すと丸ごと (数十万トークン) 読み込まれ、費用が 1 回数ドルになり、SDK の受信の上限も超える。
テキストなら Grep で見出しを探し、Read の offset / limit で一部だけ読める。

``pdftotext`` (poppler-utils) を使う。日本語の文字の対応表は poppler-data にあり、ないと空のテキストになる。
"""

from __future__ import annotations

import logging
import re
import subprocess  # nosec B404

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60
# これより短ければ、文字を取り出せていない (画像だけの PDF や、文字の対応表がないとき)
MIN_CHARS = 200

# テキストにした書類の読ませ方 (プロンプトに入れる)
READING_GUIDE = (
    "各書類の本文 (定性情報用) は数万〜数十万字のテキストです。 丸ごと読まず、 Grep で見出し "
    "(「事業等のリスク」「経営方針」「セグメント」等) の行番号を探し、 Read tool に offset と limit "
    "(200〜400 行) を付けて必要な所だけ読んでください。"
)
UNREADABLE = "(本文は読み取れません)"

_BLANK_LINES = re.compile(r"\n\s*\n")


def extract_text(pdf: bytes) -> str | None:
    """PDF の本文。取り出せなければ None。"""
    try:
        done = subprocess.run(  # nosec B603 B607 — 引数は固定で、PDF は標準入力で渡す
            ["pdftotext", "-enc", "UTF-8", "-", "-"],
            input=pdf,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("pdftotext failed: %s", exc)
        return None
    # 改ページと空行は読む量を増やすだけなので詰める
    text = _BLANK_LINES.sub("\n", done.stdout.decode("utf-8", errors="replace")).strip()
    if len(text) < MIN_CHARS:
        logger.error("pdftotext returned almost no text (%d chars)", len(text))
        return None
    return text
