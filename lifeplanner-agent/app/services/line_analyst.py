"""LINE の自然文を家計の質問として答える (返信・会話の履歴・利用の記録)。"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

import config
from repositories.conversation import add_exchange, recent_messages
from repositories.household_question import latest_asked, save_asked
from services.analyst.agent import Answer, answer_question
from services.analyst.claude_plan import ClaudePlan
from services.analyst.coverage import JST
from services.analyst.gateway import ToolLLM
from services.line_client import LineBotClient, LineTextEvent, LinkButton
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 500
HISTORY_WINDOW = timedelta(minutes=30)
HISTORY_MESSAGES = 20  # 10 往復
ANSWER_WINDOW = timedelta(days=7)  # 家族に聞いたことへの答えを待つ期間
HISTORY_CHARS = 1000  # 1 件あたり。長い答えを、呼び出しのたびに丸ごと送り直さない
_LOADING_SEC = 60  # LINE の上限
_REPLY_TOKEN_SEC = 50  # reply token は約 1 分で切れる

TOO_LONG = f"質問は {MAX_QUESTION_CHARS} 文字までにしてください。"


async def reply_to_question(
    event: LineTextEvent,
    *,
    household_id: str,
    session: AsyncSession,
    line_client: LineBotClient,
    llm: ToolLLM | ClaudePlan,
) -> None:
    question = event.text.strip()
    if not question:
        return
    if len(question) > MAX_QUESTION_CHARS:
        await line_client.reply_text(reply_token=event.reply_token, text=TOO_LONG)
        return
    started = time.monotonic()
    await _show_loading(event, line_client)
    now = datetime.now(UTC)
    history = await recent_messages(
        session,
        household_id=household_id,
        line_user_id=event.line_user_id,
        since=now - HISTORY_WINDOW,
        limit=HISTORY_MESSAGES,
    )
    answer = await answer_question(
        session,
        household_id,
        question=question,
        history=[{"role": m.role, "content": _history_text(m.content)} for m in history],
        llm=llm,
        today=now.astimezone(JST).date(),
        asked=await latest_asked(
            session,
            household_id,
            event.line_user_id,
            since=now - ANSWER_WINDOW,
            answered_since=now - HISTORY_WINDOW,
        ),
    )
    elapsed = time.monotonic() - started
    _record(answer, elapsed)
    await _send(event, answer, line_client, can_reply=elapsed < _REPLY_TOKEN_SEC)
    if answer.outcome != "unavailable":
        await add_exchange(
            session,
            household_id=household_id,
            line_user_id=event.line_user_id,
            question=question,
            answer=answer.remembered_text,
            now=now,
        )
    if answer.question is not None:
        await save_asked(
            session,
            answer.question,
            household_id,
            asked_to=event.line_user_id,
            now=datetime.now(UTC),
        )


def _history_text(content: str) -> str:
    return content if len(content) <= HISTORY_CHARS else content[:HISTORY_CHARS] + "…"


async def _show_loading(event: LineTextEvent, line_client: LineBotClient) -> None:
    try:
        await line_client.show_loading(line_user_id=event.line_user_id, seconds=_LOADING_SEC)
    except Exception as e:  # 表示が出ないだけなので、答えるほうを続ける
        logger.warning("LINE loading indicator failed: %s", type(e).__name__)


async def _send(
    event: LineTextEvent, answer: Answer, line_client: LineBotClient, *, can_reply: bool
) -> None:
    link = _page_link(answer)
    if can_reply:
        try:
            await line_client.reply_text(
                reply_token=event.reply_token,
                text=answer.full_text,
                quick_replies=answer.choices,
                link=link,
            )
            return
        except Exception as e:
            logger.warning("LINE reply failed; sending as push: %s", type(e).__name__)
    await line_client.push_text(
        line_user_id=event.line_user_id, text=answer.full_text, quick_replies=answer.choices, link=link
    )


def _page_link(answer: Answer) -> LinkButton | None:
    if not config.settings.web_url or answer.outcome not in ("answered", "table"):
        return None
    return LinkButton(label="グラフで見る", url=config.settings.web_url)


def _record(answer: Answer, elapsed: float) -> None:
    """質問と答えの中身は残さない。"""
    from instrumentation import emit_business

    emit_business(
        domain="household_qa",
        action="answered",
        attributes={
            "outcome": answer.outcome,
            "tools": list(answer.tools),
            "asked": answer.question.kind if answer.question else "",
            "llm_calls": answer.llm_calls,
            "rejected": answer.rejected,
            "elapsed_ms": round(elapsed * 1000),
        },
    )
