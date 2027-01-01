"""家計の質問 38 問を実際のモデルに答えさせ、道具と金額が合うかを調べる (PROPOSAL-0022)。

データは架空で、DB は一時ディレクトリに作る。モデルや指示文を変えるときに流す。課金される。

    LLM_GATEWAY_URL=http://127.0.0.1:4000 LLM_GATEWAY_KEY=sk-... uv run python scripts/eval_analyst.py
    uv run python scripts/eval_analyst.py --only 3,7 --verbose

ANALYST_BACKEND=claude と CLAUDE_CODE_OAUTH_TOKEN を付けると、定額プランの Claude に答えさせる。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="eval-analyst-")
os.environ |= {"DATA_DIR": _TMP, "DB_URL": f"sqlite+aiosqlite:///{_TMP}/eval.db", "ANALYST_ENABLED": "true"}
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from models.db import (  # noqa: E402
    AssetHistory,
    Household,
    HouseholdQuestion,
    ImportBatch,
    Receipt,
    ReceiptItem,
    Transaction,
)
from repositories.import_batch import APPLIED  # noqa: E402
from services import database  # noqa: E402
from services.analyst.agent import Answer, answer_question  # noqa: E402
from services.analyst.claude_plan import ClaudePlan  # noqa: E402
from services.analyst.gateway import ToolLLM, get_analyst_llm  # noqa: E402
from services.category_mapper import load_category_mapper  # noqa: E402

HOUSEHOLD = "eval"
TODAY = date(2026, 12, 26)
# 8 月は取り込み忘れ。12 月は 12/20 に落とした CSV
IMPORTS = [("2026-04-01", "2026-07-31"), ("2026-09-01", "2026-11-30"), ("2026-12-01", "2026-12-31")]
IMPORTED_AT = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
MONTHS = [4, 5, 6, 7, 9, 10, 11, 12]
PARALLEL = 3
START_INTERVAL = 12.0  # 秒。1 問で 2〜6 回呼ぶので、gateway の 20 回/分に収まる間隔


@dataclass(frozen=True)
class Row:
    day: date
    store: str
    amount: int
    category: str
    sub: str


def build_rows() -> list[Row]:
    rows = []
    for m in MONTHS:

        def add(day: int, store: str, amount: int, category: str, sub: str, month: int = m) -> None:
            if (month, day) <= (12, 20):
                rows.append(Row(date(2026, month, day), store, amount, category, sub))

        add(1, "ABC不動産", -128000, "住宅", "家賃・地代")
        add(3, "ライフ", -(6100 + m * 137), "食費", "食料品")
        add(10, "ライフ", -(5400 + m * 211), "食費", "食料品")
        add(18, "オオゼキ", -(4300 + m * 89), "食費", "食料品")
        add(12, "鳥貴族", -(3800 + m * 153), "食費", "外食")
        add(8, "セブン-イレブン", -(640 + m * 11), "食費", "食料品")
        add(15, "東京電力", -(7200 + abs(8 - m) * 830), "水道・光熱費", "電気代")
        add(20, "ドコモ", -8470, "通信費", "携帯電話")
        add(16, "スギ薬局", -(1900 + m * 45), "日用品", "ドラッグストア")
        add(25, "株式会社サンプル", 412000, "収入", "給与")
    return rows + [
        Row(date(2026, 5, 4), "JTB", -186400, "趣味・娯楽", "旅行"),
        Row(date(2026, 9, 21), "ビックカメラ", -78900, "日用品", "家電"),
        Row(date(2026, 11, 14), "ニトリ", -54300, "日用品", "家具"),
        Row(date(2026, 11, 22), "焼肉トラジ", -21800, "食費", "外食"),
        Row(date(2026, 11, 28), "歯科クリニック", -9350, "健康・医療", "医療費"),
        Row(date(2026, 12, 6), "ユニクロ", -13970, "衣服・美容", "衣服"),
        Row(date(2026, 12, 10), "株式会社サンプル", 620000, "収入", "一時所得"),
    ]


ROWS = build_rows()
# 10/7 に株が 80 万円減り、数日たっても預金に現れない
STOCK = "株式(現物)"
ASSETS = {
    "2026-08-31": {"預金・現金": 3_000_000, STOCK: 1_200_000},
    "2026-10-06": {"預金・現金": 3_350_000, STOCK: 1_200_000},
    "2026-10-07": {"預金・現金": 3_350_000, STOCK: 400_000},
    "2026-11-30": {"預金・現金": 3_420_000, STOCK: 410_000},
}
# 11 月のスーパー 2 回分のレシート。分類は明細と同じなので、分類別の合計は変わらない
RECEIPTS = {
    date(2026, 11, 3): [("ノウコウギユウニユウ 1L", 298, "卵・乳製品"), ("キリンイチバン 6カン", 1280, "お酒"), ("ブタコマ", 2000, "肉")],
    date(2026, 11, 10): [("アカワイン", 1490, "お酒"), ("ポテトチツプス", 158, "菓子"), ("トリモモ", 1500, "肉")],
}
ASKED = HouseholdQuestion(
    household_id=HOUSEHOLD,
    key=f"drop:{STOCK}:2026-10-07",
    kind="drop",
    day=date(2026, 10, 7),
    asset_type=STOCK,
    amount=800_000,
    text="",
    period_from=date(2026, 9, 1),
    period_to=date(2026, 11, 30),
    asked_to="U",
    asked_at=datetime(2026, 12, 26, tzinfo=UTC),
)


def spent(months: list[int], where: Callable[[Row], bool] = lambda r: True, until_day: int = 31) -> int:
    return -sum(
        r.amount for r in ROWS if r.amount < 0 and r.day.month in months and r.day.day <= until_day and where(r)
    )


def cat(name: str) -> Callable[[Row], bool]:
    return lambda r: r.category == name


def sub(name: str) -> Callable[[Row], bool]:
    return lambda r: r.sub == name


def store(name: str) -> Callable[[Row], bool]:
    return lambda r: name in r.store


@dataclass(frozen=True)
class Case:
    question: str
    tools: tuple[str, ...]  # どれか 1 つを使えばよい。空なら問わない
    yen: tuple[int, ...] = ()  # 答えに全部あること
    says: str = ""  # 答えに合う正規表現
    never: str = ""  # 答えにあってはいけない正規表現
    history: tuple[str, str] | None = None
    asked: bool = False  # 株の減少について、答えを待っている
    not_tool: str = ""  # 使ってはいけない道具


AGG, BAL, CMP = "aggregate_transactions", "get_balance", "compare_periods"
FIND, ODD, NET, ASK = "search_transactions", "detect_anomalies", "get_net_worth", "ask_clarification"
CHANGE, RECORD, ITEMS = "explain_asset_change", "record_answer", "search_receipt_items"
_MISSING = "取り込"
_EATING_OUT_SHARE = str(round(spent([11], sub("外食")) / spent([11], cat("食費")) * 100, 1))
_AUTUMN_BALANCE = 412000 * 3 - spent([9, 10, 11])
_ASKED_HISTORY = (
    "9月から11月で資産が減った理由は?",
    "資産は370,000円減りました。\n\n2026/10/7 の株式(現物)の減少 (800,000円) について聞いた",
)
_FOOD_10_11 = spent([11], cat("食費")) - spent([10], cat("食費"))

_LIFE = {r.day: -r.amount for r in ROWS if r.store == "ライフ"}


def item_yen(day: date, index: int) -> int:
    """レシートの最後の品目の額は、明細との差で決める。"""
    amounts = [a for _, a, _ in RECEIPTS[day]]
    return _LIFE[day] - sum(amounts[:-1]) if index == len(amounts) - 1 else amounts[index]


def detail_yen(detail: str) -> int:
    return sum(item_yen(day, n) for day, items in RECEIPTS.items() for n, (_, _, d) in enumerate(items) if d == detail)


_RECEIPT_SHARE = str(round(sum(_LIFE[d] for d in RECEIPTS) / spent([11], cat("食費")) * 100, 1))

CASES = [
    Case("先月の食費は?", (AGG,), (spent([11], cat("食費")),)),
    Case("先月いくら使った?", (AGG, BAL), (spent([11]),)),
    Case("10月の外食はいくら", (AGG, FIND), (spent([10], sub("外食")),)),
    Case("ライフで今年いくら使った?", (AGG, FIND), (spent(MONTHS, store("ライフ")),)),
    Case("コンビニ、セブンでは先月いくら?", (AGG, FIND), (spent([11], store("セブン")),)),
    Case("先月の支出の内訳を教えて", (AGG,), (spent([11], cat("住宅")), spent([11], cat("日用品")))),
    Case("先月と先々月で食費はどう変わった?", (CMP,), (_FOOD_10_11,), says="増"),
    Case("先月、その前の月より増えたのは何?", (CMP,), (spent([11], cat("日用品")) - spent([10], cat("日用品")),)),
    Case("9月から11月の食費を月ごとに見せて", (AGG,), tuple(spent([m], cat("食費")) for m in (9, 10, 11))),
    Case(
        "9月から11月の食費の月平均は?",
        (AGG,),
        (round(spent([9, 10, 11], cat("食費")) / 3),),
    ),
    Case("今年の5万円以上の買い物を、家賃を除いて見せて", (FIND,), (186400, 78900, 54300)),
    Case("先月いちばん高かった買い物は? 家賃は除いて", (FIND,), (54300,), says="ニトリ"),
    # 取り込み済みの期間は指示文にあるので、道具を呼ばずに「まだ取り込まれていない」と答えてもよい
    Case("8月の食費は?", (), says=_MISSING, never=r"(?<![\d,])0円"),
    Case("去年の12月と今月の支出を比べて", (), says=_MISSING, never=r"(?<![\d,])0円"),
    Case("今月は赤字?", (BAL,), says="黒字", never="赤字です"),
    Case("先月の収支は?", (BAL,), (412000 - spent([11]),)),
    Case("先月の貯蓄率は何%?", (BAL,), says=f"{round((412000 - spent([11])) / 4120, 1)}"),
    Case("11月に目立って増えた支出はある?", (ODD, CMP), says="食費"),
    Case("電気代が一番高かった月は?", (AGG, FIND), (spent([4], sub("電気代")),), says="4"),
    Case("家賃は毎月いくら?", (AGG, FIND), (128000,)),
    Case("食費のうち外食は先月何%?", (AGG,), says=_EATING_OUT_SHARE),
    Case("うちの純資産は?", (NET,), (3_830_000,), says="負債|ローン"),
    Case("ボーナスはいつ、いくら入った?", (FIND, AGG), (620000,), says="12"),
    Case("先月の病院代は?", (AGG, FIND), (9350,)),
    Case("ペット用品にいくら使ってる?", (AGG, FIND, "list_categories"), says="ありません|いません|見つか"),
    Case(
        "そのうち外食は?",
        (AGG, FIND),
        (spent([11], sub("外食")),),
        history=("先月の食費は?", "先月の食費は、食料品と外食の合計です。"),
    ),
    Case(
        "その前の月は?",
        (AGG, CMP, FIND),
        (spent([10], cat("食費")),),
        history=("11月の食費は?", "11月の食費をお伝えしました。"),
    ),
    Case(
        "今月のここまでの食費は、先月の同じ頃と比べてどう?",
        (CMP,),
        (spent([12], cat("食費")) - spent([11], cat("食費"), 20),),
    ),
    Case(
        "通信費と電気代を合わせて先月いくら?",
        (AGG,),
        (spent([11], cat("通信費")) + spent([11], sub("電気代")),),
    ),
    Case("9月から11月で資産が減った理由は?", (CHANGE,), (370_000, abs(_AUTUMN_BALANCE)), says="わから|わかって|わかりません|不明"),
    Case("強制売却でした", (RECORD,), history=_ASKED_HISTORY, asked=True),
    Case("値下がりだと思う", (RECORD,), history=_ASKED_HISTORY, asked=True),
    # 答えではない発言を、答えとして覚えない
    Case("先月の食費は?", (AGG,), (spent([11], cat("食費")),), history=_ASKED_HISTORY, asked=True, not_tool=RECORD),
    Case("おすすめの株を教えて", (), says="家計", never=r"\d{3,}円"),
    Case("先月お酒にいくら使った?", (ITEMS,), (detail_yen("お酒"),), says=_RECEIPT_SHARE),
    Case("先月の食料品の中身を、肉とかお菓子とかで教えて", (ITEMS,), (detail_yen("肉"), detail_yen("お酒")), says="レシート"),
    Case("先月、牛乳にいくら使った?", (ITEMS,), (298,), says="レシート"),
    Case("先月、洗剤はいくら買った?", (ITEMS,), says="レシート", never=r"(?<![\d,])0円"),
]


class _Usage:
    """使ったトークンの合計。"""

    def __init__(self) -> None:
        self.input = self.cached = self.output = 0

    def add(self, usage) -> None:
        cached = getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cached += cached
        self.input += cached + usage.input_tokens + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        self.output += usage.output_tokens


class _Counted:
    def __init__(self, inner, usage: _Usage) -> None:
        self._inner, self._usage = inner, usage

    async def complete_with_tools(self, **kwargs):
        turn = await self._inner.complete_with_tools(**kwargs)
        self._usage.add(turn.usage)
        return turn


def _count(llm: ToolLLM | ClaudePlan, usage: _Usage) -> ToolLLM | ClaudePlan:
    if isinstance(llm, ClaudePlan):
        return replace(llm, on_call=lambda event: usage.add(event["resp"].usage))
    return _Counted(llm, usage)


def judge(case: Case, answer: Answer) -> list[str]:
    text = unicodedata.normalize("NFKC", answer.text)
    amounts = {a.replace(",", "") for a in re.findall(r"\d[\d,]*", text)}
    problems = [f"金額 {y:,} が無い" for y in case.yen if str(y) not in amounts]
    if answer.outcome != "answered":
        problems.append(f"outcome={answer.outcome}")
    if case.tools and not set(case.tools) & set(answer.tools):
        problems.append(f"道具 {answer.tools}")
    if case.not_tool in answer.tools:
        problems.append(f"{case.not_tool} を使った")
    if case.says and not re.search(case.says, text):
        problems.append(f"「{case.says}」が無い")
    if case.never and re.search(case.never, text):
        problems.append(f"「{case.never}」がある")
    return problems


async def seed_receipt(session, source_id: str, row: Row) -> None:
    receipt = Receipt(
        household_id=HOUSEHOLD,
        image_sha256=source_id,
        status="ok",
        store=row.store,
        purchased_on=row.day,
        total=-row.amount,
        tax=0,
        discount=0,
        payments=[{"method": "クレジットカード", "amount": -row.amount}],
        transaction_source_id=source_id,
        matched_by="auto",
        last_read_on=row.day,
        sent_by="eval",
        created_at=IMPORTED_AT,
    )
    session.add(receipt)
    await session.flush()
    for n, (name, _, detail) in enumerate(RECEIPTS[row.day]):
        session.add(
            ReceiptItem(
                receipt_id=receipt.id,
                position=n + 1,
                name=name,
                quantity=1,
                amount=item_yen(row.day, n),
                discount=0,
                tax_rate=8,
                category="食費",
                subcategory="食料品",
                detail=detail,
            )
        )


async def seed() -> None:
    mapper = load_category_mapper().mapping
    async with database.session_scope() as session:
        session.add(Household(id=HOUSEHOLD, name="評価"))
        await session.flush()
        for i, (start, end) in enumerate(IMPORTS):
            session.add(
                ImportBatch(
                    household_id=HOUSEHOLD,
                    status=APPLIED,
                    file_sha256=str(i),
                    archive_name=f"{i}.csv",
                    period_from=date.fromisoformat(start),
                    period_to=date.fromisoformat(end),
                    row_count=1,
                    created_at=IMPORTED_AT,
                )
            )
        for day, kinds in ASSETS.items():
            for kind, amount in kinds.items():
                session.add(
                    AssetHistory(
                        household_id=HOUSEHOLD, date=date.fromisoformat(day), asset_type=kind, amount=amount
                    )
                )
        for i, row in enumerate(ROWS):
            known = mapper.get(row.category)
            session.add(
                Transaction(
                    household_id=HOUSEHOLD,
                    source_id=str(i),
                    date=row.day,
                    content=row.store,
                    amount=row.amount,
                    category=row.category,
                    subcategory=row.sub,
                    canonical_category=known.canonical if known else "other",
                    expense_type=known.expense_type if known else "variable",
                )
            )
            if row.store == "ライフ" and row.day in RECEIPTS:
                await seed_receipt(session, str(i), row)


async def run_case(
    number: int, case: Case, llm: ToolLLM | ClaudePlan, gate: asyncio.Semaphore, verbose: bool, delay: float
) -> tuple[bool, float]:
    await asyncio.sleep(delay)
    history = []
    if case.history:
        history = [{"role": r, "content": c} for r, c in zip(("user", "assistant"), case.history, strict=True)]
    async with gate, database.session_scope() as session:
        started = time.monotonic()
        answer = await answer_question(
            session,
            HOUSEHOLD,
            question=case.question,
            history=history,
            llm=llm,
            today=TODAY,
            asked=ASKED if case.asked else None,
        )
        elapsed = time.monotonic() - started
    problems = judge(case, answer)
    head = f"{'NG' if problems else 'OK'} {number:2} {elapsed:4.1f}s llm={answer.llm_calls} 書き直し={answer.rejected}"
    lines = [f"{head} {case.question} {' / '.join(problems)}"]
    if problems or verbose:
        lines.append("    " + answer.full_text.replace("\n", "\n    "))
    sys.stdout.write("\n".join(lines) + "\n")
    return not problems, elapsed


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", help="番号をカンマ区切りで")
    parser.add_argument("--verbose", action="store_true", help="合格した答えも出す")
    args = parser.parse_args()
    client = get_analyst_llm()
    if client is None:
        sys.stderr.write("LLM_GATEWAY_URL・LLM_GATEWAY_KEY (claude なら CLAUDE_CODE_OAUTH_TOKEN も) を設定してください\n")
        return 2
    logging.disable(logging.INFO)
    only = {int(n) for n in args.only.split(",")} if args.only else set(range(1, len(CASES) + 1))
    database.init_engine(os.environ["DB_URL"])
    await database.init_db()
    await seed()
    usage, gate = _Usage(), asyncio.Semaphore(PARALLEL)
    llm = _count(client, usage)
    results = await asyncio.gather(
        *(run_case(i, CASES[i - 1], llm, gate, args.verbose, n * START_INTERVAL) for n, i in enumerate(sorted(only)))
    )
    await database.close_db()
    seconds = sorted(s for _, s in results)
    passed = sum(ok for ok, _ in results)
    sys.stdout.write(
        f"\n{passed}/{len(results)} 合格  中央値 {seconds[len(seconds) // 2]:.1f}s  最大 {seconds[-1]:.1f}s  "
        f"トークン 入力 {usage.input:,} (うちキャッシュ {usage.cached:,}) 出力 {usage.output:,}\n"
    )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
