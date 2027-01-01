"""道具の引数。LLM が書いた値なので、ここで必ず検証する。

Field の description は道具の説明として LLM に送る (実際の分類や店名などは書かない)。
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from services.receipts.categories import DETAILS

MAX_PERIOD_DAYS = 366 * 10
MAX_ROWS = 30

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Kind = Literal["expense", "income"]
GroupBy = Literal["month", "category", "subcategory", "store", "weekday"]


class ToolParams(BaseModel):
    # hide_input: 検証エラーの文に値を入れない
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


def _check_period(start: date, end: date) -> None:
    if start > end:
        raise ValueError("期間の開始日が終了日より後です")
    if (end - start).days > MAX_PERIOD_DAYS:
        raise ValueError("期間は 10 年までです")


class Filters(ToolParams):
    categories: list[Name] = Field(
        default=[], max_length=20, description="大項目の名前。複数ならどれかに当たるもの。空ならすべて"
    )
    subcategories: list[Name] = Field(
        default=[],
        max_length=20,
        description="中項目の名前。複数ならどれかに当たるもの。空ならすべて。"
        "categories と両方書くと、両方に当たるものだけになる。"
        "大項目と中項目をまたいで合計するときは、categories を空にして中項目だけを並べる",
    )
    store_keywords: list[Name] = Field(
        default=[],
        max_length=10,
        description="店名の一部。表記ゆれ (カタカナ・英字) も並べる。どれかに当たるもの。空ならすべて",
    )
    expense_type: Literal["any", "fixed", "variable"] = Field(
        default="any", description="fixed=固定費、variable=変動費"
    )


class PeriodParams(ToolParams):
    start_date: date = Field(description="開始日 YYYY-MM-DD")
    end_date: date = Field(description="終了日 YYYY-MM-DD (この日を含む)")

    @model_validator(mode="after")
    def _period(self) -> PeriodParams:
        _check_period(self.start_date, self.end_date)
        return self


class AggregateParams(PeriodParams, Filters):
    kind: Kind = Field(default="expense", description="expense=支出、income=収入")
    group_by: GroupBy = Field(
        default="category",
        description="内訳のまとめ方。month=月、category=大項目、subcategory=中項目、store=店、weekday=曜日",
    )
    top_n: int = Field(default=10, ge=1, le=MAX_ROWS, description="内訳の件数 (月と曜日では使わない)")


class CompareParams(Filters):
    a_start_date: date = Field(description="期間 A (新しいほう) の開始日 YYYY-MM-DD")
    a_end_date: date = Field(description="期間 A の終了日")
    b_start_date: date = Field(description="期間 B (比べる基準) の開始日")
    b_end_date: date = Field(description="期間 B の終了日")
    kind: Kind = Field(default="expense", description="expense=支出、income=収入")
    group_by: Literal["category", "subcategory", "store"] = Field(
        default="category", description="増減の内訳のまとめ方"
    )
    align_days: bool = Field(
        default=False,
        description="true なら、期間 A のうちデータがある日数に B の日数もそろえる。A が月や年の途中のときに使う",
    )
    top_n: int = Field(default=10, ge=1, le=MAX_ROWS, description="内訳の件数 (増減の大きい順)")

    @model_validator(mode="after")
    def _periods(self) -> CompareParams:
        _check_period(self.a_start_date, self.a_end_date)
        _check_period(self.b_start_date, self.b_end_date)
        return self


class SearchParams(PeriodParams, Filters):
    kind: Literal["expense", "income", "any"] = Field(default="expense", description="any=両方")
    min_yen: int = Field(default=0, ge=0, description="この金額以上。0 なら条件なし")
    max_yen: int = Field(default=0, ge=0, description="この金額以下。0 なら条件なし")
    order_by: Literal["amount_desc", "date_desc"] = Field(
        default="date_desc", description="amount_desc=金額の大きい順、date_desc=新しい順"
    )
    limit: int = Field(default=10, ge=1, le=MAX_ROWS, description="返す明細の件数")


class ItemParams(PeriodParams):
    item_keywords: list[Name] = Field(
        default=[],
        max_length=20,
        description="品名の一部。レシートの品名は略したカタカナが多いので、表記ゆれや略し方も並べる。"
        "どれかに当たるもの。空ならすべて",
    )
    details: list[Literal[DETAILS]] = Field(
        default=[], description="品目の細かい分け方。どれかに当たるもの。空ならすべて"
    )
    categories: list[Name] = Field(default=[], max_length=20, description="大項目の名前 (食料品などの中項目は不可)。空ならすべて")
    store_keywords: list[Name] = Field(default=[], max_length=10, description="店名の一部。空ならすべて")
    group_by: Literal["detail", "item", "category", "store", "month"] = Field(
        default="detail", description="内訳のまとめ方。detail=細かい分け方、item=品名、category=大項目、store=店、month=月"
    )
    top_n: int = Field(default=10, ge=1, le=MAX_ROWS, description="内訳の件数")


class AnomalyParams(ToolParams):
    month: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", description="調べる月 YYYY-MM")


class NetWorthParams(ToolParams):
    as_of: date = Field(description="この日の時点 YYYY-MM-DD")


class RecordAnswerParams(ToolParams):
    meaning: Literal["sold", "fell", "moved", "display", "income", "spent", "other", "unknown"] = Field(
        description="家族の答えの意味。sold=資産を売ったお金 (強制売却も)、fell=値下がり、"
        "moved=別の口座や資産に移した、display=連携や表示の都合、income=臨時の収入、"
        "spent=買い物や支払い、other=そのほか (聞いたことへの「違う」も)、unknown=わからない"
    )


class NoParams(ToolParams):
    pass


class ClarifyParams(ToolParams):
    question: str = Field(min_length=1, max_length=200, description="聞き返す文。金額は書かない")
    choices: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]] = Field(
        min_length=2, max_length=4, description="選択肢。そのまま次の質問になる短い文 (20 文字まで)"
    )
