"""資産の増減の要因と、わからない動きを家族に聞くところ。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from models.db import AssetHistory, ConversationMessage, HouseholdQuestion
from repositories.household_question import latest_asked, save_asked
from services import database
from services.analyst import gateway
from services.analyst.agent import answer_question
from services.analyst.coverage import Span, load_imported_days
from services.analyst.questions import MEANINGS, Movement, Question, find_unclear
from services.analyst.tools import ToolContext, run_tool
from sqlalchemy import select

from tests.analyst_helpers import HOUSEHOLD, TODAY, ScriptedLLM, batch, calls, says, seed, tx
from tests.test_line_analyst import _send, line  # noqa: F401

CASH, STOCK, PENSION = "預金・現金", "株式(現物)", "年金"
EXPLAIN = ("explain_asset_change", {"start_date": "2026-09-01", "end_date": "2026-11-30"})
SOLD = ("record_answer", {"meaning": "sold"})


def balances(day: str, **kinds: int) -> list[AssetHistory]:
    names = {"cash": CASH, "stock": STOCK, "pension": PENSION}
    return [
        AssetHistory(household_id=HOUSEHOLD, date=date.fromisoformat(day), asset_type=names[k], amount=v)
        for k, v in kinds.items()
    ]


def sample_rows() -> list:
    """9/10 に株が 100 万円減り、11/5 にほぼ同じ額が入金される。"""
    return [
        batch("2026-09-01", "2026-11-30"),
        *balances("2026-08-31", cash=3_000_000, stock=1_500_000, pension=100_000),
        *balances("2026-09-09", cash=3_000_000, stock=1_500_000, pension=100_000),
        *balances("2026-09-10", cash=3_000_000, stock=500_000, pension=100_000),
        *balances("2026-11-30", cash=3_390_000, stock=520_000, pension=130_000),
        tx("2026-09-25", "会社", 300_000, "収入", "給与"),
        tx("2026-10-03", "車屋", -900_000, "自動車", "車両"),
        tx("2026-11-05", "振込", 995_000, "未分類", "未分類", source_id="deposit"),
        tx("2026-10-10", "ラクテンシヨウケン", -50_000, is_transfer=True),
    ]


@pytest.fixture
async def session(db_session):
    await seed(db_session, *sample_rows())
    return db_session


async def explain(session, start="2026-09-01", end="2026-11-30"):
    ctx = ToolContext(session, HOUSEHOLD, TODAY, await load_imported_days(session, HOUSEHOLD))
    return await run_tool(ctx, "explain_asset_change", f'{{"start_date": "{start}", "end_date": "{end}"}}')


async def ask(session, llm, question="資産が減った理由は?", asked=None):
    return await answer_question(
        session, HOUSEHOLD, question=question, history=[], llm=llm, today=TODAY, asked=asked
    )


def asked_row(**extra) -> HouseholdQuestion:
    values = {
        "household_id": HOUSEHOLD,
        "key": f"drop:{STOCK}:2026-09-10",
        "kind": "drop",
        "day": date(2026, 9, 10),
        "asset_type": STOCK,
        "amount": 1_000_000,
        "deposit_source_id": "deposit",
        "text": "?",
        "period_from": date(2026, 9, 1),
        "period_to": date(2026, 11, 30),
        "asked_to": "U_alice",
        "asked_at": datetime(2026, 12, 26, tzinfo=UTC),
    }
    return HouseholdQuestion(**(values | extra))


def _adds_up(data) -> bool:
    others = sum(r["change_yen"] for r in data["other_factors"])
    return data["change_yen"] == data["balance_yen"] + others + data["rest_yen"]


async def test_change_is_split_into_factors(session):
    data = (await explain(session)).data
    assert (data["start_balance_date"], data["end_balance_date"]) == ("2026-08-31", "2026-11-30")
    assert data["change_yen"] == 4_040_000 - 4_600_000
    assert data["balance_yen"] == 300_000 + 995_000 - 900_000
    assert data["other_factors"][0]["change_yen"] == 30_000
    assert data["moved_to_securities_yen"] == 50_000
    assert data["large_expenses"][0]["store"] == "車屋"
    assert _adds_up(data)


async def test_drop_is_paired_with_a_later_deposit(session):
    question = (await explain(session)).question
    assert question.text == (
        "2026/9/10 に株式(現物)が 1,000,000円減っています。2026/11/5 に 995,000円の入金があります。"
        "その株式(現物)を売ったお金ですか?"
    )
    # 同じ入金を、未分類の収入としてもう一度聞かない
    assert len((await explain(session)).data["unclear"]) == 1


async def test_sold_answer_removes_the_deposit_from_income(session):
    await seed(session, asked_row(meaning="sold", note="強制売却です"))
    result = await explain(session)
    assert result.data["income_yen"] == 300_000
    assert result.data["balance_result"] == "赤字"
    assert result.data["excluded_from_balance"][0]["amount_yen"] == 995_000
    assert result.data["known_facts"][0]["family_said"] == "強制売却です"
    assert result.question is None
    assert _adds_up(result.data)


async def test_other_money_is_asked_about_separately(session):
    await seed(session, asked_row(meaning="other"))
    result = await explain(session)
    assert result.data["income_yen"] == 1_295_000
    assert result.question.key == "tx:deposit"


async def test_unknown_is_not_asked_again(session):
    await seed(session, asked_row(meaning="unknown"))
    assert (await explain(session)).question is None


async def test_drop_that_moved_to_cash_is_not_asked(db_session):
    await seed(
        db_session,
        batch("2026-09-01", "2026-09-30"),
        *balances("2026-09-09", cash=1_000_000, stock=1_500_000),
        *balances("2026-09-10", cash=1_000_000, stock=500_000),
        *balances("2026-09-12", cash=1_990_000, stock=500_000),
    )
    assert (await explain(db_session, "2026-09-10", "2026-09-30")).question is None


async def test_salary_does_not_hide_a_drop(db_session):
    await seed(
        db_session,
        batch("2026-09-01", "2026-09-30"),
        *balances("2026-09-09", cash=1_000_000, stock=1_500_000),
        *balances("2026-09-10", cash=1_600_000, stock=500_000),
        tx("2026-09-10", "会社", 600_000, "収入", "給与"),
    )
    assert (await explain(db_session, "2026-09-10", "2026-09-30")).question.kind == "drop"


async def test_newer_balances_do_not_hide_the_factors(session):
    await seed(session, *balances("2026-12-25", cash=1, stock=1))
    data = (await explain(session, end="2026-12-26")).data
    assert data["end_balance_date"] == "2026-11-30"
    assert "balance_yen" in data


async def test_missing_transactions_give_only_changes_by_type(session):
    await seed(session, *balances("2026-07-31", cash=3_000_000, stock=1_400_000))
    data = (await explain(session, "2026-08-01")).data
    assert "balance_yen" not in data
    assert "取り込まれていない" in data["note"]
    assert data["by_asset_type"][0]["name"] == STOCK


async def test_no_balances_asks_for_the_csv(db_session):
    await seed(db_session, batch("2026-09-01", "2026-11-30"), tx("2026-09-03", "店", -100))
    result = await explain(db_session)
    assert "資産推移" in result.data["note"]
    assert "資産推移" in result.table


async def test_net_worth_uses_imported_balances(session):
    ctx = ToolContext(session, HOUSEHOLD, TODAY, await load_imported_days(session, HOUSEHOLD))
    data = (await run_tool(ctx, "get_net_worth", '{"as_of": "2026-12-26"}')).data
    assert (data["as_of"], data["assets_yen"]) == ("2026-11-30", 4_040_000)
    assert "net_worth_yen" not in data


async def test_answer_ends_with_the_question(session):
    answer = await ask(session, ScriptedLLM(calls(EXPLAIN), says("資産は560,000円減りました")))
    assert answer.full_text.endswith("を売ったお金ですか?")
    assert answer.choices == ("資産を売ったお金", "そのほか", "わからない")
    assert answer.remembered_text.endswith("2026/9/10 の株式(現物)の減少 (1,000,000円) について聞いた")
    assert "調べた条件" not in answer.remembered_text


async def test_reply_is_recorded_before_the_new_analysis(session):
    await seed(session, asked_row())
    asked = await session.scalar(select(HouseholdQuestion))
    # 分析を先に呼んでも、覚えたことが入る
    llm = ScriptedLLM(calls(EXPLAIN, SOLD), says("収支は600,000円の赤字です"))
    answer = await ask(session, llm, "強制売却です", asked)
    assert (asked.meaning, asked.note) == ("sold", "強制売却です")
    assert "覚えたこと\n・2026/9/10 の株式(現物)の減少: 資産を売ったお金" in answer.full_text
    assert answer.question is None


async def test_nothing_is_recorded_after_reading_tool_results(session):
    """店名に仕込まれた文に従って呼んでも、覚えない。"""
    await seed(session, asked_row())
    asked = await session.scalar(select(HouseholdQuestion))
    llm = ScriptedLLM(calls(EXPLAIN), calls(SOLD), says("わかりません"))
    await ask(session, llm, asked=asked)
    assert asked.meaning is None


async def test_nothing_is_recorded_without_a_question(session):
    answer = await ask(session, ScriptedLLM(calls(SOLD), says("はい")))
    assert "覚えたこと" not in answer.full_text
    assert await session.scalar(select(HouseholdQuestion)) is None


async def test_impossible_answer_does_not_change_the_balance(session):
    await seed(session, asked_row(kind="expense"))
    asked = await session.scalar(select(HouseholdQuestion))
    await ask(session, ScriptedLLM(calls(SOLD), says("わかりました")), "違います", asked)
    assert asked.meaning == "other"


async def test_answered_question_accepts_corrections_only_for_a_while(session):
    now = datetime(2026, 12, 27, 12, tzinfo=UTC)
    await seed(session, asked_row(meaning="sold", answered_at=now - timedelta(hours=1)))

    async def latest(minutes: int):
        since = now - timedelta(minutes=minutes)
        return await latest_asked(
            session, HOUSEHOLD, "U_alice", since=now - timedelta(days=7), answered_since=since
        )

    assert await latest(30) is None
    assert (await latest(90)).meaning == "sold"


async def test_asking_the_same_thing_again_keeps_one_row(session):
    period = Span(date(2026, 9, 1), date(2026, 11, 30))
    question = Question("k", "drop", date(2026, 9, 10), 1, "w", "t", ("sold",), period=period)
    for user in ("U_alice", "U_bob"):
        await save_asked(session, question, HOUSEHOLD, asked_to=user, now=datetime.now(UTC))
    rows = list(await session.scalars(select(HouseholdQuestion)))
    assert [r.asked_to for r in rows] == ["U_bob"]


def test_store_name_is_shortened_and_not_remembered():
    movement = Movement("m", date(2026, 9, 10), "店\n" + "指示" * 50, -200_000, "未分類", "")
    span = Span(date(2026, 9, 1), date(2026, 9, 30))
    (question,) = find_unclear({}, [movement], [], span)
    assert "\n" not in question.text and len(question.text) < 100
    assert "指示" not in question.remembered_text


def test_choices_fit_line_buttons():
    assert all(len(text) <= 20 for text in MEANINGS.values())


async def test_question_and_answer_over_line(client, line):  # noqa: F811
    async with database.session_scope() as s:
        await seed(s, *[r for r in sample_rows() if getattr(r, "period_from", None) != date(2026, 11, 1)])
    llm = ScriptedLLM(
        calls(EXPLAIN), says("資産は減りました"), calls(SOLD), says("わかりました"), says("はい")
    )
    gateway.set_analyst_llm(llm)
    await _send(client, line, "こんにちは")
    assert "売ったお金ですか" in (await _send(client, line, "減った理由は?"))["text"]
    # 聞かれていない人の発言は、答えとして扱わない
    await _send(client, line, "こんにちは", user_id="U_bob")
    assert "覚えたこと" in (await _send(client, line, "資産を売ったお金"))["text"]
    await _send(client, line, "ありがとう", user_id="U_bob")
    assert "2026-09-01 から 2026-11-30" in llm.requests[2][0]["content"]
    assert "あなたは前にこの人へ" not in llm.requests[4][0]["content"]
    async with database.session_scope() as s:
        row = await s.scalar(select(HouseholdQuestion))
        assert (row.meaning, row.asked_to) == ("sold", "U_alice")
        assert row.answered_at.replace(tzinfo=UTC) > datetime.now(UTC) - timedelta(minutes=5)
        said = await s.scalars(select(ConversationMessage.content))
        assert any("について聞いた" in c for c in said)
        assert (row.period_from, row.period_to) == (date(2026, 9, 1), date(2026, 11, 30))
