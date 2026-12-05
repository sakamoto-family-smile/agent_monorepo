"""重複の判定 (PROPOSAL-0021 §4.3)。フォームの登録・`重複` コマンド・(PR4 の) 取り込みで同じものを使う。

比べる前に、保存する値とは別の「比較用のキー」を作る。判定は 3 段階。

| 判定    | 条件 |
|---------|------|
| exact   | 名前が同じ、かつ (郵便番号が同じ または 住所が同じ) |
| suspect | 名前が同じで住所が違う / ふりがなが同じで (郵便番号 または 住所) が同じ |
| info    | 住所だけが同じ (家族・連名の可能性) |

DB には関わらない純粋な関数だけを置く (読み出しは repositories 側)。
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations

from app.domain import nfkc, to_hiragana


class Level(StrEnum):
    EXACT = "exact"
    SUSPECT = "suspect"
    INFO = "info"


LEVEL_ORDER = {Level.EXACT: 0, Level.SUSPECT: 1, Level.INFO: 2}
LEVEL_LABEL = {Level.EXACT: "同じ人", Level.SUSPECT: "同じ人かも", Level.INFO: "同じ住所"}

_KANJI_DIGITS = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_KANJI_NUM_RE = re.compile(r"[〇一二三四五六七八九十]+(?=丁目|番地|番|号)")
_DASHES_RE = re.compile(r"[‐‑‒–—―−ー－ｰ]")
_UNIT_RE = re.compile(r"(?<=\d)(丁目|番地|番|号|の)")
_MULTI_DASH_RE = re.compile(r"-{2,}")
_STREET_RE = re.compile(r"\d[\d-]*$")


def _kanji_to_int(text: str) -> int:
    """「十二」「二十三」「三」→ 数。百以上は住所の丁目・番地に出ないので扱わない。"""
    if "十" not in text:
        return int("".join(str(_KANJI_DIGITS[c]) for c in text))
    tens, _, ones = text.partition("十")
    return (_KANJI_DIGITS[tens] if tens else 1) * 10 + (_KANJI_DIGITS[ones] if ones else 0)


def _compact(value: str | None) -> str:
    return "".join(nfkc(value or "").split())


def name_key(name: str | None) -> str:
    return _compact(name)


def kana_key(kana: str | None) -> str:
    return to_hiragana(_compact(kana))


def address_key(address: str | None) -> str:
    """「東京都千代田区千代田一丁目2番3号」→「東京都千代田区千代田1-2-3」。"""
    v = _compact(address)
    v = _KANJI_NUM_RE.sub(lambda m: str(_kanji_to_int(m.group(0))), v)
    # 数字に挟まれた長音・ダッシュ類はハイフンに
    v = re.sub(r"(?<=\d)" + _DASHES_RE.pattern + r"(?=\d)", "-", v)
    v = _UNIT_RE.sub("-", v)
    v = _MULTI_DASH_RE.sub("-", v)
    return v.rstrip("-")


def street_key(address: str | None) -> str:
    """住所の末尾の番地 (「1-2-3」)。郵便番号が同じときは、ここだけを比べる (市区町村の書き方の違いを吸収)。"""
    m = _STREET_RE.search(address_key(address))
    return m.group(0) if m else ""


@dataclass(frozen=True)
class Person:
    """比べる対象の 1 人 (DB の行・フォームの入力・取り込みの行のどれでもよい)。"""

    name: str
    address1: str
    kana: str | None = None
    postal_code: str | None = None
    id: int | None = None


@dataclass(frozen=True)
class Verdict:
    level: Level
    reasons: tuple[str, ...]


def _same_address(a: Person, b: Person) -> bool:
    if address_key(a.address1) and address_key(a.address1) == address_key(b.address1):
        return True
    street = street_key(a.address1)
    return bool(a.postal_code and a.postal_code == b.postal_code and street and street == street_key(b.address1))


def compare(a: Person, b: Person) -> Verdict | None:
    """2 人を比べる。重複の疑いが無ければ None。"""
    same_name = bool(name_key(a.name)) and name_key(a.name) == name_key(b.name)
    same_kana = bool(kana_key(a.kana)) and kana_key(a.kana) == kana_key(b.kana)
    same_postal = bool(a.postal_code) and a.postal_code == b.postal_code
    same_address = _same_address(a, b)

    if same_name and (same_postal or same_address):
        return Verdict(Level.EXACT, ("名前", "住所" if same_address else "郵便番号"))
    if same_name:
        return Verdict(Level.SUSPECT, ("名前（住所は違う）",))
    if same_kana and (same_postal or same_address):
        return Verdict(Level.SUSPECT, ("ふりがな", "住所" if same_address else "郵便番号"))
    if same_address:
        return Verdict(Level.INFO, ("住所",))
    return None


@dataclass(frozen=True)
class Match:
    other: Person
    verdict: Verdict


def find_matches(target: Person, candidates: Iterable[Person]) -> list[Match]:
    """target と重なる人を、判定の強い順に返す。同じ id は比べない (編集中の本人)。"""
    matches = [
        Match(other=c, verdict=v)
        for c in candidates
        if not (target.id is not None and c.id == target.id)
        and (v := compare(target, c)) is not None
    ]
    return sorted(matches, key=lambda m: (LEVEL_ORDER[m.verdict.level], m.other.id or 0))


@dataclass(frozen=True)
class Pair:
    a: Person
    b: Person
    verdict: Verdict


def _blocks(people: Sequence[Person]) -> set[tuple[int, int]]:
    """同じ名前・ふりがな・郵便番号・住所のどれかを持つ組だけを候補にする (総当たりを避ける)。"""
    buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i, p in enumerate(people):
        for kind, key in (
            ("n", name_key(p.name)),
            ("k", kana_key(p.kana)),
            ("p", p.postal_code or ""),
            ("a", address_key(p.address1)),
        ):
            if key:
                buckets[(kind, key)].append(i)
    return {pair for idx in buckets.values() for pair in combinations(idx, 2)}


def find_pairs(people: Sequence[Person], *, levels: frozenset[Level] = frozenset({Level.EXACT, Level.SUSPECT})) -> list[Pair]:
    pairs = []
    for i, j in sorted(_blocks(people)):
        verdict = compare(people[i], people[j])
        if verdict is not None and verdict.level in levels:
            pairs.append(Pair(a=people[i], b=people[j], verdict=verdict))
    return sorted(pairs, key=lambda p: (LEVEL_ORDER[p.verdict.level], p.a.id or 0, p.b.id or 0))
