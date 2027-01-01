"""レシートの店名と、明細の店名が同じ店を指すかを見る。"""

from __future__ import annotations

import re
import unicodedata

# 短い名前は、ほかの店の名前の一部になりやすい
MIN_PART = 3

_COMPANY = re.compile(r"株式会社|有限会社|合同会社|\((?:株|有|同)\)")
_PAYMENT = re.compile(r"/(?:id|quicpay|nfc|visa|suica|paypay)$")
# カードの売上票は、小さいカナを大きいカナで印字する
_LARGE_KANA = str.maketrans("ァィゥェォッャュョヮヵヶ", "アイウエオツヤユヨワカケ")


def normalize(name: str) -> str:
    """全角・半角、大文字・小文字、ひらがな・カタカナ、空白と記号の違いを無くす。"""
    text = unicodedata.normalize("NFKC", name).casefold()
    text = _PAYMENT.sub("", _COMPANY.sub("", text))
    text = "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in text).translate(_LARGE_KANA)
    return "".join(c for c in text if c.isalnum() and c != "ー")


def is_same_store(a: str, b: str) -> bool:
    """どちらも normalize() したもの。「◯◯ 駅前店」と「◯◯」のように、片方がもう片方を含めば同じとみなす。"""
    short, long = sorted((a, b), key=len)
    return bool(short) and (short == long or (len(short) >= MIN_PART and short in long))
