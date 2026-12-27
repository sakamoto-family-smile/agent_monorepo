"""数字だけではわからない動きを見つけて、家族に聞く文を作る。

聞く文と選択肢は LLM に書かせず、ここで作る。答えは household_questions に残り、
次の分析 (asset_change.py) が使う。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from models.db import HouseholdQuestion
from repositories.asset_history import History
from services.analyst.coverage import Span

CASH = "預金・現金"
UNCATEGORIZED = "未分類"

# 投資の値動きと区別するため、1 日で大きく減ったものだけを聞く
MIN_DROP_YEN = 300_000
MIN_DROP_RATIO = 0.2
_MAX_GAP = timedelta(days=7)  # 残高の間隔がこれより空くと、1 日の動きとは言えない
_SETTLE = timedelta(days=3)  # 売った代金が、別の資産として現れるまで
_COVERED_RATIO = 0.5  # 減った額のこれだけがほかの資産に現れていれば、移っただけとみなす
# 後から入ったお金を、減った資産の代金とみなす範囲
_PAIR_WITHIN = timedelta(days=180)
_PAIR_TOLERANCE = 0.03
MIN_UNCATEGORIZED_YEN = 100_000

DROP, INCOME, EXPENSE = "drop", "income", "expense"

# 答えの意味 → 選択肢の文。押すとその人の発言になるので、それだけで意味が通る短い文にする (20 文字まで)
MEANINGS = {
    "sold": "資産を売ったお金",
    "fell": "値下がりしただけ",
    "moved": "別の口座や資産に移した",
    "display": "連携や表示の都合",
    "income": "臨時の収入",
    "spent": "買い物や支払い",
    "other": "そのほか",
    "unknown": "わからない",
}
# 資産の形が変わっただけで、収入でも支出でもないもの
NOT_BALANCE = frozenset({"sold", "moved"})
# 聞いたことの種類ごとに、ありうる答え
_POSSIBLE = {
    DROP: {"sold", "fell", "moved", "display", "other", "unknown"},
    INCOME: {"sold", "moved", "income", "other", "unknown"},
    EXPENSE: {"spent", "moved", "other", "unknown"},
}
_MAX_STORE_CHARS = 30


@dataclass(frozen=True)
class Movement:
    """集計に入る明細 1 行。"""

    source_id: str
    day: date
    store: str
    yen: int  # 支出は負
    category: str
    subcategory: str

    @property
    def is_uncategorized(self) -> bool:
        return self.category == UNCATEGORIZED


@dataclass(frozen=True)
class Question:
    key: str
    kind: str
    day: date
    amount: int
    what: str  # 何が起きたか。店名は入れない (指示文にも載せるため)
    text: str
    meanings: tuple[str, ...]
    asset_type: str = ""
    deposit_source_id: str = ""
    period: Span | None = None  # 聞くもとになった分析の期間

    @property
    def choices(self) -> tuple[str, ...]:
        return tuple(MEANINGS[m] for m in self.meanings)

    @property
    def remembered_text(self) -> str:
        """会話の履歴に残す文。店名に紛れた指示が、答えを覚える呼び出しに届かないようにする。"""
        return f"{self.what} ({self.amount:,}円) について聞いた"


def possible_meaning(kind: str, meaning: str) -> str:
    """ありえない答え (支出を「売ったお金」など) は、収支から外さないよう「そのほか」にする。"""
    return meaning if meaning in _POSSIBLE[kind] else "other"


def _day(day: date) -> str:
    return f"{day.year}/{day.month}/{day.day}"


def describe(kind: str, day: date, asset_type: str) -> str:
    if kind == DROP:
        return f"{_day(day)} の{asset_type}の減少"
    return f"{_day(day)} の{'入金' if kind == INCOME else '支出'}"


def _income_between(movements: list[Movement], after: date, until: date) -> int:
    return sum(m.yen for m in movements if m.yen > 0 and after < m.day <= until)


def _moved_to_other_assets(
    history: History, asset_type: str, before: date, day: date, drop: int, movements: list[Movement]
) -> bool:
    """減った分が、数日のうちにほかの資産に現れたか (給与などの収入で増えた分は除く)。"""

    def others(d: date) -> int:
        return sum(yen for name, yen in history[d].items() if name != asset_type)

    base = others(before)
    return any(
        others(d) - base - _income_between(movements, before, d) >= drop * _COVERED_RATIO
        for d in history
        if day <= d <= day + _SETTLE
    )


def _find_deposit(drop: int, day: date, movements: list[Movement]) -> Movement | None:
    """減った額とほぼ同じ、後からの入金。"""
    near = [
        m
        for m in movements
        if day <= m.day <= day + _PAIR_WITHIN
        and abs(m.yen - drop) <= drop * _PAIR_TOLERANCE
        and "給与" not in m.subcategory
    ]
    return min(near, key=lambda m: abs(m.yen - drop), default=None)


def _drop_question(asset_type: str, day: date, drop: int, deposit: Movement | None) -> Question:
    text = f"{_day(day)} に{asset_type}が {drop:,}円減っています。"
    if deposit is None:
        text += "何があったか教えてください。"
        meanings = ("sold", "fell", "moved", "unknown")
    else:
        text += f"{_day(deposit.day)} に {deposit.yen:,}円の入金があります。その{asset_type}を売ったお金ですか?"
        meanings = ("sold", "other", "unknown")
    return Question(
        key=f"{DROP}:{asset_type}:{day}",
        kind=DROP,
        day=day,
        amount=drop,
        what=describe(DROP, day, asset_type),
        text=text,
        meanings=meanings,
        asset_type=asset_type,
        deposit_source_id=deposit.source_id if deposit else "",
    )


def _drops(history: History, movements: list[Movement], span: Span) -> Iterable[Question]:
    days = list(history)
    for before, day in zip(days, days[1:], strict=False):
        if not span.start <= day <= span.end or day - before > _MAX_GAP:
            continue
        for asset_type, had in history[before].items():
            drop = had - history[day].get(asset_type, 0)
            if asset_type == CASH or drop < max(MIN_DROP_YEN, had * MIN_DROP_RATIO):
                continue
            if _moved_to_other_assets(history, asset_type, before, day, drop, movements):
                continue
            yield _drop_question(asset_type, day, drop, _find_deposit(drop, day, movements))


def _uncategorized_question(m: Movement) -> Question:
    kind = INCOME if m.yen > 0 else EXPENSE
    verb = "入金" if kind == INCOME else "支出"
    store = " ".join(m.store.split())[:_MAX_STORE_CHARS]
    return Question(
        key=f"tx:{m.source_id}",
        kind=kind,
        day=m.day,
        amount=abs(m.yen),
        what=describe(kind, m.day, ""),
        text=f"{_day(m.day)} に「{store}」の {abs(m.yen):,}円の{verb}があります (未分類)。何のお金ですか?",
        meanings=("sold", "income", "moved", "unknown")
        if kind == INCOME
        else ("spent", "moved", "other", "unknown"),
        deposit_source_id=m.source_id,
    )


def find_unclear(
    history: History, movements: list[Movement], known: list[HouseholdQuestion], span: Span
) -> list[Question]:
    """期間の中の、数字だけではわからない動き。答えのあるものは除き、金額の大きい順。"""
    answered = {q.key for q in known if q.meaning}
    # 減った資産の代金として聞いた入金を、もう一度「何のお金ですか」と聞かない
    explained = {q.deposit_source_id for q in known if q.meaning and q.meaning != "other"}
    drops = [q for q in _drops(history, movements, span) if q.key not in answered]
    explained |= {q.deposit_source_id for q in drops}
    others = [
        _uncategorized_question(m)
        for m in movements
        if m.is_uncategorized
        and span.start <= m.day <= span.end
        and abs(m.yen) >= MIN_UNCATEGORIZED_YEN
        and m.source_id not in explained
        and f"tx:{m.source_id}" not in answered
    ]
    return sorted([*drops, *others], key=lambda q: q.amount, reverse=True)
