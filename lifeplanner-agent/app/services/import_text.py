"""取り込みの結果を LINE の文にする。"""

from __future__ import annotations

import calendar
import re
from datetime import date

from repositories.import_batch import HELD
from services.import_service import DUPLICATE, ImportOutcome, Period

_CONFIRM_PATTERN = re.compile(r"取り?込み?\s*確定")


def is_confirm_text(text: str) -> bool:
    return _CONFIRM_PATTERN.fullmatch(text.strip()) is not None


def _period_label(period: Period | None) -> str:
    if period is None:
        return "CSV"
    start, end = period.start, period.end
    last_day = calendar.monthrange(start.year, start.month)[1]
    if (start.year, start.month) == (end.year, end.month) and (
        start.day == 1 and end.day == last_day
    ):
        return f"{start.year}年{start.month}月分"
    if (start, end) == (date(start.year, 1, 1), date(start.year, 12, 31)):
        return f"{start.year}年分"
    return f"{start:%Y/%m/%d}〜{end:%Y/%m/%d} 分"


def _notes(outcome: ImportOutcome) -> list[str]:
    notes = []
    if outcome.parsed.skipped_invalid:
        notes.append(
            f"※ 読めない行が {outcome.parsed.skipped_invalid} 件ありました。"
            "ME で消した明細の取り消しはしていません。"
        )
    elif outcome.period is None:
        notes.append(
            "※ ファイル名から期間がわからないため、ME で消した明細の取り消しはしていません。"
            "ME からダウンロードしたときの名前のまま送ってください。"
        )
    return notes


def format_outcome(outcome: ImportOutcome) -> str:
    label = _period_label(outcome.period)
    if outcome.status == DUPLICATE:
        return f"{label}は取り込み済みです (前回と同じ内容)。"
    if outcome.status == HELD:
        return (
            f"{label}の取り込みを止めています。反映すると {outcome.removed} 件が取り消されます。\n"
            "CSV が途中で切れていないか確かめて、問題なければ「取り込み 確定」と送ってください。"
        )
    summary = (
        f"{label}を取り込みました。"
        f"新規 {outcome.inserted}・更新 {outcome.updated}・取り消し {outcome.removed}"
    )
    return "\n".join([summary, *_notes(outcome)])
