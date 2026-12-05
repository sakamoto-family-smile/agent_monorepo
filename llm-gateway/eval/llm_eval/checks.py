"""取り込みのたびに 1 件ずつ見る検査 (PROPOSAL-0018 §4.4 の ①②、§4.3 のガードレール)。

- ① 株価の基準日が、分析した時点で取れたはずの直近の営業日か
- ② 最後の行の判断を読み取れたか、予測帯があるときに免責文があるか、
  本文の予測帯・起点価格が保存した値と 1% を超えて違わないか
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from llm_eval.calendar import NYSE, is_business_day, market_for_ticker

JST = ZoneInfo("Asia/Tokyo")

# 終値が取得元に載るまでの余裕を見た時刻 (JST)。採点の is_due より遅めにして誤報を避ける
_TSE_AVAILABLE = time(17, 0)
_NYSE_AVAILABLE = time(8, 0)  # 翌日の JST
MISMATCH_TOLERANCE = 0.01

# 免責文は言い回しが多少変わってもよい。要点の 2 語がそろっていれば足りる
_DISCLAIMER_KEYS = ("投資助言", "自己責任")
# 値のあとに % や 倍 が続くもの (「現在値から約1.4%上」) は率なので読まない。途中で切って 1 を読むのも防ぐ
_NUMBER = r"([0-9][0-9,]*(?:\.[0-9]+)?)(?![0-9.,]*\s*[%％倍])"
# 「P10: 1,234.5」「P10 は 1234 円」など。P と数値の間は 12 文字まで。
# 間に別の帯の名前 (「P10 と P90 …」の P90) があれば読まない。P90 の 90 を P10 の値と取り違えるため。
# 間に 幅・差・比 があれば、ラベルからの差の量 (「P90 までの幅（約211円）」「現在値比」) なので読まない
_GAP = r"(?:(?!P[0-9])[^0-9\n幅差比]){0,12}"
# 名前の直後の括弧の注記 (「P10（下位10%）: 3,300」) は読み飛ばす。中の 10 を値と取り違えるため。
# 括弧の中が数値だけ (「P10（1,748.47）」) なら注記ではなく値なので、飛ばさずに読む
_NOTE = r"(?:\s*[（(](?![0-9,.\s]+[）)])[^）)\n]{0,12}[）)])?"
_BAND_RE = {p: re.compile(rf"P{p}(?![0-9]){_NOTE}{_GAP}{_NUMBER}") for p in (10, 25, 50, 75, 90)}
# 起点価格は、ラベルの直後 (区切り・括弧・「は」「約」・太字の記号だけを挟む) の値だけを読む。
# 「現在値が**上**（+305円）」「現在値はSMA20…」のように文が続く所の数字は別の量なので読まない
_BASE_GAP = r"[\s:：|｜（()）=＝は約*]{0,8}"
_BASE_RE = re.compile(rf"(?:起点価格|現在値){_BASE_GAP}{_NUMBER}")
# 「P10 と P90 はそれぞれ …」「P10・P50・P90 は …」「P25〜P75 は …」のように帯の名前を並べた所。
# どの値がどの帯か読めないので見ない
_BAND_LIST_RE = re.compile(r"P[0-9]{2}(?:\s*(?:と|・|、|,|/|〜|～|及び|および)\s*P[0-9]{2})+")


def parse_created_at(value: Any) -> datetime | None:
    """エージェントの created_at (SQLite の CURRENT_TIMESTAMP は UTC でタイムゾーンなし)。"""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def expected_base_date(created_at: datetime, market: str) -> date:
    """分析した時点で終値が取れたはずの、いちばん新しい営業日。"""
    local = created_at.astimezone(JST)
    if market == NYSE:
        # 米国の d 日の終値は、JST で d+1 日の朝に載る
        candidate = local.date() - timedelta(days=1)
        if local.time() < _NYSE_AVAILABLE:
            candidate -= timedelta(days=1)
    else:
        candidate = local.date() if local.time() >= _TSE_AVAILABLE else local.date() - timedelta(days=1)
    while not is_business_day(candidate, market):
        candidate -= timedelta(days=1)
    return candidate


def _to_float(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def _differs(found: float, stored: float) -> bool:
    return stored != 0 and abs(found - stored) / abs(stored) > MISMATCH_TOLERANCE


def number_mismatches(text: str, bands: dict[str, float] | None, base_close: float | None) -> list[dict]:
    """本文に書かれた予測帯・起点価格のうち、保存した値と食い違うもの。本文になければ判定しない。"""
    out: list[dict] = []
    listed = [m.span() for m in _BAND_LIST_RE.finditer(text)]
    for p, pattern in _BAND_RE.items():
        stored = (bands or {}).get(str(p))
        if stored is None:
            continue
        for m in pattern.finditer(text):
            if any(start <= m.start() < end for start, end in listed):
                continue
            found = _to_float(m.group(1))
            if found is not None and _differs(found, float(stored)):
                out.append({"item": f"P{p}", "text": found, "stored": float(stored)})
                break
    if base_close:
        for m in _BASE_RE.finditer(text):
            found = _to_float(m.group(1))
            if found is not None and _differs(found, float(base_close)):
                out.append({"item": "base_close", "text": found, "stored": float(base_close)})
                break
    return out


def check_report(report: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """内部 API の 1 件を検査して `report_checks` の行にする。"""
    text = report.get("report_text") or ""
    bands = report.get("forecast_bands") or None
    if bands:
        bands = {str(k): v for k, v in bands.items()}
    status = report.get("input_status") or {}
    base_raw = status.get("base_date") or report.get("base_date")
    base = date.fromisoformat(str(base_raw)[:10]) if base_raw else None
    created = parse_created_at(report.get("created_at"))
    expected = expected_base_date(created, market_for_ticker(report["ticker"])) if created else None
    mismatches = number_mismatches(text, bands, report.get("base_close"))
    # 再実行 (保存した過去の入力) と過去の日付の分析 (backfill) は、基準日が古いのが正しい
    stale = (base < expected) if (base and expected) else (base is None)
    if report.get("run_kind") in ("replay", "backfill"):
        stale = False
    return {
        "report_id": report["id"],
        "checked_at": now or datetime.now(UTC),
        "expected_base_date": expected,
        "stale_input": stale,
        "stance_missing": not report.get("stance"),
        "disclaimer_missing": (not all(k in text for k in _DISCLAIMER_KEYS)) if bands else None,
        "number_mismatch": bool(mismatches),
        "detail": {"base_date": base.isoformat() if base else None, "mismatches": mismatches},
        "notified": False,
    }


def problems(row: dict[str, Any]) -> list[str]:
    """検査の行から、通知に書く問題の一覧を作る。"""
    out = []
    if row.get("stale_input"):
        base = (row.get("detail") or {}).get("base_date")
        out.append(f"株価の基準日が古い ({base or '不明'}、期待 {row.get('expected_base_date')})")
    if row.get("stance_missing"):
        out.append("最後の行の判断を読み取れない")
    if row.get("disclaimer_missing"):
        out.append("免責文がない")
    if row.get("number_mismatch"):
        items = ", ".join(m["item"] for m in (row.get("detail") or {}).get("mismatches", []))
        out.append(f"本文の数値が保存した値と違う ({items})")
    return out
