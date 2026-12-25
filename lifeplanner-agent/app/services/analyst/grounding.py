"""答えの中の数字が、道具の返した値にあるかを照らす。

見つけられるのは「道具の結果に無い数字」だけ。正しい数字を別の項目のものとして書いた誤りは見つけられない。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

_SUFFIX_KINDS = {"_yen": "yen", "_percent": "percent", "_count": "count", "_ratio": "ratio"}
_APPROX = r"(?P<approx>約|およそ|おおよそ|ほぼ|だいたい)?\s*"
_NUM = r"\d[\d,]*(?:\.\d+)?"

# 金額。億・万・千を組み合わせた書き方と、単位の無い「1,234」も拾う
_YEN = re.compile(
    _APPROX
    + rf"[¥\\]?\s*(?:(?P<oku>{_NUM})\s*億\s*)?(?:(?P<man>{_NUM})\s*万\s*)?(?:(?P<sen>{_NUM})\s*千\s*)?"
    + rf"(?P<one>{_NUM})?\s*(?P<unit>円)?(?P<vague>前後|ほど|くらい|ぐらい|程度|弱|強)?"
)
_OTHER = re.compile(_APPROX + rf"(?P<num>{_NUM})\s*(?P<unit>%|パーセント|割|件|回|倍)")
_OTHER_KINDS = {"%": "percent", "パーセント": "percent", "割": "percent", "件": "count", "回": "count", "倍": "ratio"}
_KANJI_YEN = re.compile(r"(?<![\d万億])[一二三四五六七八九十百千]+\s*万?\s*円")
_DATE = re.compile(
    r"\d{4}\s*[-/年]\s*\d{1,2}(?:\s*[-/月]\s*\d{1,2})?\s*[日月]?|\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}/\d{1,2}|\d{4}\s*年"
)
_RANK = re.compile(r"(?:上位|トップ|直近)\s*\d+\s*件?")
_BARE_YEN_MIN = 1000
# 家計の答えに要らないもの。店名に仕込まれた文で、よそへ誘導させない
_CONTACT = re.compile(r"https?://\S+|\bwww\.\S+|(?<!\d)0\d{1,4}-\d{1,4}-\d{3,4}(?!\d)", re.IGNORECASE)


@dataclass(frozen=True)
class Claim:
    """答えの中の数字 1 つ。tolerance までの差は丸めとして許す。"""

    text: str
    kind: str
    value: float
    tolerance: float


Facts = dict[str, frozenset[float]]


def _walk(data: Any, key: str = "") -> Iterator[tuple[str, float]]:
    if isinstance(data, dict):
        for k, v in data.items():
            yield from _walk(v, k)
    elif isinstance(data, list):
        for v in data:
            yield from _walk(v, key)
    elif isinstance(data, int | float) and not isinstance(data, bool):
        for suffix, kind in _SUFFIX_KINDS.items():
            if key.endswith(suffix):
                yield kind, abs(float(data))


def collect_facts(results: Iterable[dict[str, Any]]) -> Facts:
    facts: dict[str, set[float]] = {kind: set() for kind in _SUFFIX_KINDS.values()}
    for data in results:
        for kind, value in _walk(data):
            facts[kind].add(value)
    return {kind: frozenset(values) for kind, values in facts.items()}


def names_with_digits(data: Any) -> set[str]:
    """道具の結果にある店名・分類のうち、数字を含むもの (「100円ショップ」など)。"""
    if isinstance(data, dict):
        keys = ("name", "store", "category", "subcategory")
        own = {
            unicodedata.normalize("NFKC", v)
            for k, v in data.items()
            if k in keys and isinstance(v, str) and re.search(r"\d", v)
        }
        # 数字だけの名前を除くと、同じ数字の金額まで見逃す
        own = {n for n in own if re.search(r"[^\W\d_]{2,}", n)}
        return own.union(*(names_with_digits(v) for v in data.values()))
    if isinstance(data, list):
        return set().union(*(names_with_digits(v) for v in data))
    return set()


def _number(raw: str | None) -> float:
    return float(raw.replace(",", "")) if raw else 0.0


def _last_unit(raw: str, scale: float) -> float:
    """書かれた数の最後のけたの重み。3.8 (万) なら 1,000。"""
    decimals = len(raw.partition(".")[2])
    return scale / 10**decimals


def _trailing_zero_unit(value: float) -> float:
    unit = 1.0
    while value and value % (unit * 10) == 0:
        unit *= 10
    return unit


def _yen_claim(match: re.Match[str]) -> Claim | None:
    parts = {k: match[k] for k in ("oku", "man", "sen", "one")}
    has_scale = any(parts[k] for k in ("oku", "man", "sen"))
    if not any(parts.values()):
        return None
    if not match["unit"] and not has_scale:
        raw = parts["one"] or ""
        # 単位の無い数は、けた区切りがあるか大きいものだけを金額とみなす
        if "," not in raw and _number(raw) < _BARE_YEN_MIN * 10:
            return None
    scales = {"oku": 1e8, "man": 1e4, "sen": 1e3, "one": 1.0}
    value = sum(_number(raw) * scales[k] for k, raw in parts.items())
    last = next(k for k in ("one", "sen", "man", "oku") if parts[k])
    is_rounded = bool(match["approx"] or match["vague"]) or "." in (parts[last] or "")
    unit = _last_unit(parts[last] or "", scales[last]) if last != "one" else _trailing_zero_unit(value)
    return Claim(match[0].strip(), "yen", value, unit / 2 if is_rounded else 0.0)


def _other_claim(match: re.Match[str]) -> Claim:
    kind = _OTHER_KINDS[match["unit"]]
    if match["unit"] == "割":
        return Claim(match[0].strip(), kind, _number(match["num"]) * 10, _last_unit(match["num"], 10) / 2)
    tolerance = 0.0 if kind == "count" else _last_unit(match["num"], 1) / 2
    return Claim(match[0].strip(), kind, _number(match["num"]), tolerance)


def extract_claims(text: str) -> list[Claim]:
    """文の中の金額・割合・件数・倍率。日付と「上位 3 件」は除く。"""
    rest = _RANK.sub(" ", _DATE.sub(" ", text))
    claims = [_other_claim(m) for m in _OTHER.finditer(rest)]
    rest = _OTHER.sub(" ", rest)
    claims += [c for m in _YEN.finditer(rest) if (c := _yen_claim(m))]
    # 漢数字の金額は値を読まず、照らせないものとして扱う
    claims += [Claim(m[0], "yen", float("nan"), 0.0) for m in _KANJI_YEN.finditer(rest)]
    return claims


def _is_grounded(claim: Claim, facts: Facts) -> bool:
    # 浮動小数の誤差の分だけ広げる
    return any(abs(claim.value - v) <= claim.tolerance + 1e-6 for v in facts[claim.kind])


def find_contacts(text: str) -> list[str]:
    """文の中の URL と電話番号。"""
    return [m[0] for m in _CONTACT.finditer(unicodedata.normalize("NFKC", text))]


def find_ungrounded(answer: str, results: list[dict[str, Any]]) -> list[str]:
    """道具の結果に無い数字と、URL・電話番号を、書かれたとおりに返す。空なら合格。"""
    text = unicodedata.normalize("NFKC", answer)
    names = set().union(*(names_with_digits(r) for r in results))
    for name in sorted(names, key=len, reverse=True):
        text = text.replace(name, " ")
    facts = collect_facts(results)
    return find_contacts(answer) + [c.text for c in extract_claims(text) if not _is_grounded(c, facts)]
