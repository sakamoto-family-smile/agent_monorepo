"""家計のグラフのページに渡す数字と、LINE からの導線。"""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import unquote

import config
import httpx
import pytest
from household_page.data import build
from household_page.recurring import Recurring
from services import database
from services.analyst.agent import Answer
from services.analyst.coverage import load_imported_days
from services.analyst.prompt import build_system_prompt
from services.analyst.questions import Movement
from services.line_analyst import _page_link
from services.line_client import LinkButton, _text_message

from tests.analyst_helpers import HOUSEHOLD, TODAY, batch, seed, tx
from tests.test_asset_change import asked_row, balances, sample_rows


@pytest.fixture
async def session(db_session):
    await seed(db_session, *sample_rows())
    return db_session


async def view(session, months: str = "3") -> dict:
    return (await build(session, HOUSEHOLD, TODAY))["periods"][months]


async def test_factors_add_up_to_the_change(session):
    page = await view(session)
    assets = page["assets"]
    assert (page["from"], page["to"], page["complete"]) == ("2026-09-01", "2026-11-30", True)
    assert assets["change"] == 4_040_000 - 4_600_000
    assert sum(f["yen"] for f in assets["factors"]) == assets["change"]
    assert sum(t["change"] for t in assets["types"]) == assets["change"]
    assert assets["trend"][0] == ["2026-08-31", 4_600_000]
    assert assets["trend"][-1] == ["2026-11-30", assets["end"]]


async def test_months_and_categories_match_the_balance(session):
    page = await view(session)
    assert page["months"] == [
        {"month": "2026-09", "income": 300_000, "expense": 0},
        {"month": "2026-10", "income": 0, "expense": 900_000},
        {"month": "2026-11", "income": 995_000, "expense": 0},
    ]
    assert page["categories"] == [{"name": "自動車", "yen": 900_000, "subs": [("車両", 900_000)]}]
    balance = sum(m["income"] - m["expense"] for m in page["months"])
    assert page["assets"]["factors"][0]["yen"] == balance


async def test_unclear_drop_is_on_the_line_and_can_be_answered(session, monkeypatch):
    monkeypatch.setattr(config.settings, "line_bot_basic_id", "@demo")
    assets = (await view(session))["assets"]
    (unclear,) = assets["unclear"]
    assert (unclear["date"], unclear["drop"], unclear["yen"]) == ("2026-09-10", True, 1_000_000)
    assert unclear["date"] in [day for day, _ in assets["trend"]]
    assert assets["line_url"].startswith("https://line.me/R/oaMessage/%40demo/?")
    assert "2026-09-01 から 2026-11-30 の資産の増減の要因は?" in unquote(assets["line_url"])


async def test_no_link_without_the_bot_id(session):
    assert (await view(session))["assets"]["line_url"] == ""


async def test_period_starts_where_the_balances_start(session):
    page = await view(session, "12")  # 残高は 8/31 からしか無い
    assert page["from"] == "2026-09-01"
    assert [m["month"] for m in page["months"]] == ["2026-09", "2026-10", "2026-11"]


async def test_period_with_missing_details_has_no_factors(db_session):
    await seed(
        db_session,
        batch("2026-10-01", "2026-11-30"),  # 9 月の明細が無い
        *balances("2026-08-31", cash=3_000_000),
        *balances("2026-11-30", cash=2_900_000),
    )
    page = await view(db_session)
    assert page["complete"] is False
    assert page["assets"]["change"] == -100_000
    assert page["assets"]["factors"] == []


async def test_page_works_without_balances_or_details(db_session):
    assert await build(db_session, HOUSEHOLD, TODAY) == {"periods": {}}
    await seed(db_session, batch("2026-11-01", "2026-11-30"), tx("2026-11-03", "スーパー", -3_000))
    page = await view(db_session)
    assert page["assets"] is None
    assert page["complete"] is False
    assert page["categories"][0]["yen"] == 3_000


async def test_sold_money_is_not_income_even_without_balances(db_session):
    await seed(
        db_session,
        batch("2026-09-01", "2026-11-30"),
        tx("2026-11-03", "スーパー", -3_000),
        tx("2026-11-10", "入金", 995_000, source_id="deposit"),
        asked_row(meaning="sold"),
    )
    page = await view(db_session)
    assert page["assets"] is None
    assert page["months"][-1] == {"month": "2026-11", "income": 0, "expense": 3_000}


async def test_long_history_is_thinned_but_keeps_the_ends_and_the_drop(db_session):
    first = date(2025, 11, 30)
    rows = []
    for i in range(366):
        day = first + timedelta(days=i)
        stock = 1_500_000 if day < date(2026, 3, 20) else 100_000
        rows += balances(day.isoformat(), cash=3_000_000, stock=stock)
    await seed(db_session, batch("2025-12-01", "2026-11-30"), *rows)
    trend = [day for day, _ in (await view(db_session, "12"))["assets"]["trend"]]
    assert len(trend) < 80
    assert trend == sorted(trend)
    assert {"2025-11-30", "2026-03-19", "2026-03-20", "2026-11-30"} <= set(trend)


def _paid(day: str, store: str, yen: int, category: str, sub: str) -> Movement:
    return Movement(f"{day}{store}", date.fromisoformat(day), store, -yen, category, sub)


def test_monthly_payments_are_not_large_purchases():
    months = ("2026-08", "2026-09", "2026-10")
    loan = [_paid(f"{m}-27", "銀行", 120_000, "住宅", "住宅ローン") for m in months]
    fee = [_paid(f"{m}-05", f"管理 {m}", y, "住宅", "管理費") for m, y in zip(months, (20_000, 20_000, 60_000), strict=True)]
    nursery = [_paid(f"{m}-10", "保育園", y, "教養・教育", "保育料") for m, y in zip(months, (50_000, 52_000, 49_000), strict=True)]
    car = _paid("2026-10-03", "車屋", 900_000, "自動車", "車両")
    sofa = _paid("2026-10-08", "家具店", 150_000, "日用品", "家具")
    small = [_paid(f"{m}-08", "家具店", 3_000, "日用品", "家具") for m in months]
    movements = [*loan, *fee, *nursery, car, sofa, *small]
    recurring = Recurring(movements)
    assert [m for m in movements if m not in recurring] == [car, sofa]


# ---- 起動 ----


async def test_page_runs_beside_the_api(client, monkeypatch):
    import main
    from private_web import server

    ports: list[int] = []
    original = server.serve

    def on_free_port(app, *, port):
        ports.append(port)
        return original(app, port=0)

    monkeypatch.setattr(main, "serve", on_free_port)
    monkeypatch.setattr(main.settings, "web_port", 8081)
    monkeypatch.setattr(main.settings, "web_allowed_users", frozenset({"alice@example.com"}))
    async with main._private_web():
        assert ports == [8081]
    monkeypatch.setattr(main.settings, "web_port", 0)
    async with main._private_web():
        assert ports == [8081]


async def test_household_page_reads_the_line_household(client):
    from household_page import PAGE
    from private_web import create_private_app

    config.settings.line_household_id = HOUSEHOLD
    async with database.session_scope() as session:
        await seed(session, *sample_rows())
    app = create_private_app((PAGE,), allowed_users=frozenset({"alice@example.com"}))
    transport = httpx.ASGITransport(app=app)
    headers = {"Tailscale-User-Login": "alice@example.com"}
    async with httpx.AsyncClient(transport=transport, base_url="http://web.test", headers=headers) as web:
        assert set((await web.get("/household/data")).json()["periods"]) == {"3", "6", "12"}
        page = (await web.get("/household/")).text
        for path in ("/household/page.js", "/household/charts.js", "/household/page.css", "/static/base.css"):
            assert (await web.get(path)).status_code == 200
    assert "style=" not in page  # CSP で止まる


# ---- LINE からの導線 ----


def test_link_button_comes_before_the_choices():
    message = _text_message("答え", ("はい",), LinkButton("グラフで見る", "https://x.example/"))
    actions = [item.action for item in message.quick_reply.items]
    assert (actions[0].uri, actions[0].label) == ("https://x.example/", "グラフで見る")
    assert actions[1].text == "はい"
    assert _text_message("答え", ()).quick_reply is None


@pytest.mark.parametrize(
    ("url", "outcome", "shown"),
    [("https://x.example", "answered", True), ("https://x.example", "unavailable", False), ("", "answered", False)],
)
def test_link_is_shown_only_with_an_answer(monkeypatch, url, outcome, shown):
    monkeypatch.setattr(config.settings, "web_url", url)
    assert (_page_link(Answer(outcome, "t")) is not None) is shown


async def test_answers_are_short_when_the_page_exists(session):
    imported = await load_imported_days(session, HOUSEHOLD)
    assert "全体で 10 行まで" in build_system_prompt(TODAY, imported)
    assert "全体で 3 行まで" in build_system_prompt(TODAY, imported, None, True)


def test_web_settings_are_checked():
    assert config.parse_web_users(" Alice@Example.com ,, bob@example.com") == {"alice@example.com", "bob@example.com"}
    assert config.parse_web_users("") == frozenset()
    assert config.parse_web_url("https://x.example:8443/") == "https://x.example:8443"
    with pytest.raises(config.ConfigError):
        config.parse_web_url("http://x.example")
