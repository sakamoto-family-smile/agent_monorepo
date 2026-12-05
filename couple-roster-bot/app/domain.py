"""名簿の項目の定義と、入力の検証・正規化 (PROPOSAL-0021 §4.2)。

間柄・側の選択肢はここだけで管理し、トーク・フォーム・書き出しで共有する。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum


class Relation(StrEnum):
    FATHER = "父"
    MOTHER = "母"
    SIBLING = "兄弟姉妹"
    GRANDPARENT = "祖父母"
    CHILD = "子"
    RELATIVE = "親戚"
    FRIEND = "友人・知人"
    WORK = "仕事関係"
    OTHER = "その他"


class Side(StrEnum):
    HUSBAND = "夫側"
    WIFE = "妻側"
    BOTH = "共通"


RELATIONS: tuple[str, ...] = tuple(r.value for r in Relation)
SIDES: tuple[str, ...] = tuple(s.value for s in Side)

MAX_NAME = 100
MAX_ADDRESS = 200
MAX_NOTE = 1000

_KATAKANA_START = ord("ァ")
_KATAKANA_END = ord("ヶ")
_KATA_TO_HIRA = ord("ぁ") - ord("ァ")
_POSTAL_RE = re.compile(r"^(\d{3})-?(\d{4})$")
_KANA_RE = re.compile(r"^[ぁ-ゖー゛゜ 　]+$")


class ValidationError(ValueError):
    """入力が正しくない。メッセージはそのまま利用者に見せる (個人情報を含めない)。"""


def nfkc(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def to_hiragana(value: str) -> str:
    """カタカナをひらがなに (ヴ・ヵ・ヶ も含む)。それ以外の文字はそのまま。"""
    return "".join(
        chr(ord(ch) + _KATA_TO_HIRA) if _KATAKANA_START <= ord(ch) <= _KATAKANA_END else ch
        for ch in value
    )


def normalize_kana(value: str) -> str:
    # NFKC で半角カナ → 全角カナにしてからひらがなに。空白は半角 1 つに揃える
    return " ".join(to_hiragana(nfkc(value)).split())


def normalize_postal(value: str) -> str:
    """`1234567`・`123-4567`・`〒１２３−４５６７` → `123-4567`。"""
    v = nfkc(value).replace("〒", "").replace("−", "-").replace("ー", "-").replace(" ", "")
    m = _POSTAL_RE.match(v)
    if not m:
        raise ValidationError("郵便番号は 7 桁の数字で入れてください（例: 123-4567）")
    return f"{m.group(1)}-{m.group(2)}"


def _clean(value: str | None) -> str:
    return " ".join(nfkc(value or "").split())


def _required(value: str | None, label: str, max_len: int) -> str:
    v = _clean(value)
    if not v:
        raise ValidationError(f"{label}を入れてください")
    if len(v) > max_len:
        raise ValidationError(f"{label}は {max_len} 文字までです")
    return v


def _optional(value: str | None, label: str, max_len: int) -> str | None:
    v = _clean(value)
    if len(v) > max_len:
        raise ValidationError(f"{label}は {max_len} 文字までです")
    return v or None


@dataclass(frozen=True)
class EntryInput:
    """検証・正規化済みの 1 人分の入力。"""

    name: str
    address1: str
    relation: str
    kana: str | None = None
    postal_code: str | None = None
    address2: str | None = None
    side: str | None = None
    note: str | None = None

    @classmethod
    def validate(
        cls,
        *,
        name: str | None,
        address1: str | None,
        relation: str | None,
        kana: str | None = None,
        postal_code: str | None = None,
        address2: str | None = None,
        side: str | None = None,
        note: str | None = None,
    ) -> EntryInput:
        rel = _clean(relation)
        if rel not in RELATIONS:
            raise ValidationError("間柄は " + " / ".join(RELATIONS) + " から選んでください")
        sd = _clean(side) or None
        if sd is not None and sd not in SIDES:
            raise ValidationError("側は " + " / ".join(SIDES) + " から選んでください")
        kn = normalize_kana(kana or "") or None
        if kn is not None and not _KANA_RE.match(kn):
            raise ValidationError("ふりがなは ひらがな・カタカナ で入れてください")
        if kn is not None and len(kn) > MAX_NAME:
            raise ValidationError(f"ふりがなは {MAX_NAME} 文字までです")
        postal = _clean(postal_code)
        note_v = (nfkc(note or "") or None) if note else None
        if note_v is not None and len(note_v) > MAX_NOTE:
            raise ValidationError(f"メモは {MAX_NOTE} 文字までです")
        return cls(
            name=_required(name, "名前", MAX_NAME),
            address1=_required(address1, "住所", MAX_ADDRESS),
            relation=rel,
            kana=kn,
            postal_code=normalize_postal(postal) if postal else None,
            address2=_optional(address2, "建物名", MAX_ADDRESS),
            side=sd,
            note=note_v,
        )
