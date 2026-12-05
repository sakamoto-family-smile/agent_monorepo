"""週次・日次のドリフト検査と週次まとめ (PROPOSAL-0018 §4.4、§4.6 の使い方 3)。

- 毎日: データ源 (EDINET・ニュース検索) の取得失敗の割合 (直近 7 日)
- 毎週: 判断・確信度の割合 (カイ二乗)、ツールの呼び出し回数・長さ・費用・処理時間 (PSI)、
  予測帯の的中率 (Wilson)・ブライアースキル (直近 8 週)。結果は `drift_checks` に残し、まとめを LINE に送る
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, insert, select
from sqlalchemy.engine import Engine

from llm_eval import drift, funnel, metrics
from llm_eval.checks import JST, parse_created_at, problems
from llm_eval.db import (
    disturbances,
    drift_checks,
    outcomes,
    report_checks,
    report_snapshots,
)
from llm_eval.notify import Notify
from llm_eval.prices import TOPIX, MarketData

log = logging.getLogger(__name__)

RECENT_DAYS = 7
REFERENCE_WEEKS = 8
ACCURACY_WEEKS = 8
MIN_ACCURACY_N = 10
SOURCE_FAILURE_ALERT = 0.2
MIN_SOURCE_N = 5
BAND_TARGET_80 = 0.8
SCOPES = ("user", "panel")  # 再実行 (replay) は同じ入力の比較用なので割合の検査に混ぜない
# 前向きの分析 (データ源の失敗・PSI の対象)。段 3 (funnel) は選ぶ銘柄が週ごとに変わるので、判断の割合の検査には入れない
FORWARD_KINDS = ("user", "panel", "funnel", "funnel_control")
CONFIDENCES = ("high", "medium", "low")
STANCE_JA = {"bullish": "強気", "neutral": "中立", "bearish": "弱気"}
CONFIDENCE_JA = {"high": "高", "medium": "中", "low": "低"}
CAUSE_JA = {
    "market": "相場", "sector": "業種", "earnings": "決算", "corporate_action": "分割・配当",
    "news": "個別ニュース", "unknown": "不明",
}
SCOPE_JA = {
    "user": "利用者", "panel": "パネル", "replay": "再実行", "funnel": "段 3", "funnel_control": "段 3 の対照",
    "all": "全体",
}
NEWS_TOOL_PREFIX = "mcp__brave-search"
# PSI で見る数値 (input_status の項目、または snapshot の列)
PSI_FIELDS = {
    "tool_calls": "ツールの呼び出し回数",
    "report_length": "レポートの長さ",
    "cost_usd": "費用",
    "duration_ms": "処理時間",
}

Enqueue = Callable[[dict[str, Any], str], bool]
# 週次まとめの件数の行に、あるときだけ出す種類
OPTIONAL_KINDS = ("replay", "funnel", "funnel_control")


@dataclass(frozen=True)
class CheckRow:
    check: str
    scope: str
    value: float | None
    n: int | None
    alert: bool
    detail: dict[str, Any]


# ---------------------------------------------------------------------------
# 読み込み
# ---------------------------------------------------------------------------


def _local_day(created_at: Any) -> date | None:
    dt = parse_created_at(created_at)
    return dt.astimezone(JST).date() if dt else None


def load_snapshots(engine: Engine, start: date, end: date) -> list[dict[str, Any]]:
    """分析した日 (JST) が start より後、end 以前のレポート。"""
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(select(report_snapshots))]
    out = []
    for r in rows:
        day = _local_day(r.get("created_at"))
        if day is None or not (start < day <= end):
            continue
        r["day"] = day
        r["input_status"] = json.loads(r["input_status"]) if r.get("input_status") else {}
        out.append(r)
    return out


def load_scored(engine: Engine, start: date, end: date) -> list[dict[str, Any]]:
    """終了日が start より後、end 以前の採点済みのレポート (外乱のタグつき)。

    過去の日付の分析 (backfill) は、前向きの分析と分けて `llm-eval fast-summary` で見るので入れない。
    """
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                report_snapshots,
                *[c for c in outcomes.c if c.name != "report_id"],
                *[c for c in disturbances.c if c.name != "report_id"],
            )
            .join(outcomes, outcomes.c.report_id == report_snapshots.c.report_id)
            .join(disturbances, disturbances.c.report_id == report_snapshots.c.report_id, isouter=True)
            .where(
                and_(
                    report_snapshots.c.end_date > start,
                    report_snapshots.c.end_date <= end,
                    report_snapshots.c.run_kind != "backfill",
                )
            )
        ).all()
    return [dict(r._mapping) for r in rows]


def _numeric(snapshot: dict[str, Any], field: str) -> float | None:
    if field == "report_length":
        return snapshot.get("report_length")
    status = snapshot.get("input_status") or {}
    if field == "tool_calls":
        calls = status.get("tool_calls")
        return float(sum(calls.values())) if isinstance(calls, dict) else None
    value = status.get(field)
    return float(value) if isinstance(value, int | float) else None


def _period_return(data: MarketData | None, ticker: str, start: date, end: date) -> float | None:
    if data is None:
        return None
    try:
        s = data.closes(ticker, start - timedelta(days=7), end)
    except Exception as exc:  # noqa: BLE001 - 文脈の情報なので取れなくても検査は続ける
        log.warning("context return unavailable for %s: %s", ticker, exc)
        return None
    before, upto = s[s.index <= start], s[s.index <= end]
    if before.empty or upto.empty:
        return None
    return float(upto.iloc[-1] / before.iloc[-1] - 1)


# ---------------------------------------------------------------------------
# 検査
# ---------------------------------------------------------------------------


def mix_checks(
    snaps: list[dict[str, Any]], recent_start: date, data: MarketData | None, end: date, ref_start: date
) -> list[CheckRow]:
    """判断・確信度の割合を、直近 1 週と前の 8 週で比べる。同じ期間の TOPIX の騰落を並べる。"""
    context = {
        "topix_recent": _period_return(data, TOPIX, recent_start, end),
        "topix_reference": _period_return(data, TOPIX, ref_start, recent_start),
    }
    out = []
    for scope in SCOPES:
        group = [s for s in snaps if s["run_kind"] == scope]
        recent = [s for s in group if s["day"] > recent_start]
        ref = [s for s in group if s["day"] <= recent_start]
        for check, field, cats in (
            ("stance_mix", "stance", metrics.STANCES),
            ("confidence_mix", "confidence", CONFIDENCES),
        ):
            rc, fc = drift.counts([s.get(field) for s in recent]), drift.counts([s.get(field) for s in ref])
            res = drift.chi_square_homogeneity(rc, fc, cats)
            detail = {
                "recent": drift.shares(rc, cats),
                "reference": drift.shares(fc, cats),
                "insufficient": res.insufficient,
                "n_reference": res.n_reference,
                **context,
            }
            out.append(CheckRow(check, scope, res.value, res.n_recent, res.alert, detail))
    return out


def psi_checks(snaps: list[dict[str, Any]], recent_start: date) -> list[CheckRow]:
    group = [s for s in snaps if s["run_kind"] in FORWARD_KINDS]
    out = []
    for field in PSI_FIELDS:
        recent = [_numeric(s, field) for s in group if s["day"] > recent_start]
        ref = [_numeric(s, field) for s in group if s["day"] <= recent_start]
        res = drift.psi(ref, recent)
        vals = [v for v in recent if v is not None]
        refs = [v for v in ref if v is not None]
        detail = {
            "insufficient": res.insufficient,
            "n_reference": res.n_reference,
            "recent_median": _median(vals),
            "reference_median": _median(refs),
        }
        out.append(CheckRow(f"psi:{field}", "all", res.value, res.n_recent, res.alert, detail))
    return out


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    v = sorted(values)
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


def accuracy_checks(scored: list[dict[str, Any]]) -> list[CheckRow]:
    """直近 8 週の予測帯の的中率 (80% を信頼区間が含むか) とブライアースキル (0 を下回るか)。"""
    out = []
    hits = [r["band_hit_80"] for r in scored if r.get("band_hit_80") is not None]
    lo, hi = metrics.wilson_interval(sum(hits), len(hits))
    rate = sum(hits) / len(hits) if hits else None
    enough = len(hits) >= MIN_ACCURACY_N
    out.append(
        CheckRow(
            "band_hit_80", "all", rate, len(hits),
            alert=enough and not (lo <= BAND_TARGET_80 <= hi),
            detail={"ci95": [lo, hi], "insufficient": not enough},
        )
    )
    bm = [r for r in scored if r.get("brier_model") is not None and r.get("brier_base")]
    skill = (1 - sum(r["brier_model"] for r in bm) / sum(r["brier_base"] for r in bm)) if bm else None
    enough = len(bm) >= MIN_ACCURACY_N
    out.append(
        CheckRow("brier_skill", "all", skill, len(bm), alert=bool(enough and skill is not None and skill < 0),
                 detail={"insufficient": not enough})
    )
    return out


def source_failure_checks(snaps: list[dict[str, Any]]) -> list[CheckRow]:
    """直近 7 日の EDINET の取得失敗と、ニュース検索の失敗の割合。"""
    group = [s for s in snaps if s["run_kind"] in FORWARD_KINDS]
    out = []
    for source in ("edinet", "news"):
        flags = [_source_failed(s["input_status"], source) for s in group]
        flags = [f for f in flags if f is not None]
        rate = sum(flags) / len(flags) if flags else None
        alert = len(flags) >= MIN_SOURCE_N and rate is not None and rate > SOURCE_FAILURE_ALERT
        out.append(CheckRow(f"source_failure:{source}", "all", rate, len(flags), alert, {}))
    return out


def _source_failed(status: dict[str, Any], source: str) -> bool | None:
    if source == "edinet":
        ok = status.get("edinet_ok")
        return None if ok is None else not ok
    calls = {k: v for k, v in (status.get("tool_calls") or {}).items() if k.startswith(NEWS_TOOL_PREFIX)}
    if not calls:
        return None  # 検索を使わなかった分析は数えない
    errors = sum(v for k, v in (status.get("tool_errors") or {}).items() if k.startswith(NEWS_TOOL_PREFIX))
    return errors > 0


# ---------------------------------------------------------------------------
# 保存
# ---------------------------------------------------------------------------


def save_checks(engine: Engine, rows: Iterable[CheckRow], window_end: date) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        for r in rows:
            conn.execute(
                delete(drift_checks).where(
                    and_(drift_checks.c.check == r.check, drift_checks.c.scope == r.scope,
                         drift_checks.c.window_end == window_end)
                )
            )
            conn.execute(
                insert(drift_checks).values(
                    check=r.check, scope=r.scope, window_end=window_end, value=r.value, n=r.n,
                    alert=r.alert, detail=json.dumps(r.detail, ensure_ascii=False), notified=False,
                    created_at=now,
                )
            )


def _was_alerting(engine: Engine, check: str, scope: str, before: date) -> bool:
    with engine.connect() as conn:
        row = conn.execute(
            select(drift_checks.c.alert)
            .where(and_(drift_checks.c.check == check, drift_checks.c.scope == scope,
                        drift_checks.c.window_end < before))
            .order_by(drift_checks.c.window_end.desc())
            .limit(1)
        ).first()
    return bool(row and row.alert)


# ---------------------------------------------------------------------------
# 文面
# ---------------------------------------------------------------------------


def _rate(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def _signed(v: float | None, digits: int = 1) -> str:
    return "—" if v is None else f"{v * 100:+.{digits}f}%"


def _shares_text(shares: dict[str, float], names: dict[str, str]) -> str:
    return "・".join(f"{names[k]} {_rate(v)}" for k, v in shares.items())


def describe_alert(row: CheckRow) -> str:
    d = row.detail
    if row.check in ("stance_mix", "confidence_mix"):
        names = STANCE_JA if row.check == "stance_mix" else CONFIDENCE_JA
        label = "判断" if row.check == "stance_mix" else "確信度"
        return (
            f"{label}の割合が変化（{SCOPE_JA[row.scope]}、p={row.value:.3f}）: "
            f"前 8 週 {_shares_text(d['reference'], names)} → 今週 {_shares_text(d['recent'], names)}"
            f"（TOPIX 今週 {_signed(d.get('topix_recent'))}、前 8 週 {_signed(d.get('topix_reference'))}）"
        )
    if row.check.startswith("psi:"):
        field = row.check.split(":", 1)[1]
        return (
            f"{PSI_FIELDS[field]}の分布が変化（PSI {row.value:.2f}）: 中央値 "
            f"{_num(d.get('reference_median'))} → {_num(d.get('recent_median'))}"
        )
    if row.check == "band_hit_80":
        lo, hi = d["ci95"]
        return f"予測帯 P10〜P90 の的中率 {_rate(row.value)}（95% 区間 {_rate(lo)}〜{_rate(hi)}、目安 80%、{row.n} 件）"
    if row.check == "brier_skill":
        return f"ブライアースキルが負（{row.value:+.3f}、{row.n} 件）: 過去の割合で答える予測に負けている"
    if row.check == "replay_change":
        changed = "、".join(
            f"{c['ticker']} {STANCE_JA.get(c['from'], c['from'])}→{STANCE_JA.get(c['to'], c['to'])}"
            for c in d.get("changed", [])[:5]
        )
        return (
            f"再実行で、同じ入力なのに判断が変わった割合が {_rate(row.value)}（直近 4 週 {row.n} 組、しきい値 40%）"
            + (f": {changed}" if changed else "")
        )
    if row.check.startswith("source_failure:"):
        source = "EDINET" if row.check.endswith("edinet") else "ニュース検索"
        return f"{source}の取得失敗が直近 7 日で {_rate(row.value)}（{row.n} 件中、しきい値 20%）"
    return f"{row.check} ({row.scope}): {row.value}"


def _num(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:,.0f}" if abs(v) >= 100 else f"{v:,.2f}"


def _hit_line(label: str, rows: list[dict[str, Any]], field: str, target: str = "") -> str:
    vals = [r[field] for r in rows if r.get(field) is not None]
    if not vals:
        return f"{label}: —"
    lo, hi = metrics.wilson_interval(sum(vals), len(vals))
    return f"{label}: {_rate(sum(vals) / len(vals))}（{_rate(lo)}〜{_rate(hi)}、{len(vals)} 件{target}）"


def _skill(rows: list[dict[str, Any]], model: str, base: str) -> float | None:
    usable = [r for r in rows if r.get(model) is not None and r.get(base)]
    if not usable:
        return None
    return 1 - sum(r[model] for r in usable) / sum(r[base] for r in usable)


def _news_cause(row: dict[str, Any]) -> str | None:
    try:
        detail = json.loads(row.get("detail") or "{}")
    except (TypeError, ValueError):
        return None
    return ((detail.get("news") or {}).get("cause")) or None


def build_summary(
    *,
    start: date,
    end: date,
    week_snaps: list[dict[str, Any]],
    week_scored: list[dict[str, Any]],
    window_scored: list[dict[str, Any]],
    alerts: list[CheckRow],
    version_changes: list[dict[str, Any]],
    problem_count: int,
    replay: CheckRow | None = None,
    funnel_lines: list[str] | None = None,
) -> str:
    kinds = drift.counts([s["run_kind"] for s in week_snaps])
    lines = [
        f"[株価分析の評価] 週次まとめ {start:%m/%d}〜{end:%m/%d}",
        "分析: " + " / ".join(f"{SCOPE_JA.get(k, k)} {kinds.get(k, 0)} 件" for k in ("user", "panel", *OPTIONAL_KINDS)
                              if kinds.get(k) or k not in OPTIONAL_KINDS),
        f"採点: 今週 {len(week_scored)} 件（直近 {ACCURACY_WEEKS} 週 {len(window_scored)} 件）",
        f"■ 直近 {ACCURACY_WEEKS} 週の精度（95% 区間）",
        _hit_line("方向（TOPIX 比）", window_scored, "hit_rel"),
        _hit_line("方向（絶対）", window_scored, "hit_abs"),
        _hit_line("予測帯 P10〜P90", window_scored, "band_hit_80", "、目安 80%"),
        _hit_line("予測帯 P25〜P75", window_scored, "band_hit_50", "、目安 50%"),
    ]
    b, c = _skill(window_scored, "brier_model", "brier_base"), _skill(window_scored, "crps_model", "crps_base")
    lines.append(
        f"ブライアースキル {'—' if b is None else f'{b:+.3f}'} / CRPS スキル {'—' if c is None else f'{c:+.3f}'}"
        "（0 より大きければ単純な予測に勝っている）"
    )
    causes = drift.counts([r.get("primary_cause") for r in week_scored])
    if causes:
        lines.append("■ 今週の予測帯の外れ: " + "・".join(f"{CAUSE_JA.get(k, k)} {v}" for k, v in causes.items()))
        if causes.get("unknown", 0) * 2 > sum(causes.values()):
            lines.append("  「不明」が半分を超えています。モデル側の変化を疑ってください")
    misses = sorted(
        (r for r in week_scored if r.get("band_hit_80") is False),
        key=lambda r: abs((r.get("ret_abs") or 0) - (r.get("ret_bench") or 0)),
        reverse=True,
    )[:3]
    for r in misses:
        stance = STANCE_JA.get(r.get("stance") or "", "判断なし")
        rel = (r.get("ret_abs") or 0) - (r.get("ret_bench") or 0)
        cause = CAUSE_JA.get(r.get("primary_cause") or "", "—")
        name = r.get("company_name") if r.get("company_name") not in (None, r["ticker"]) else ""
        label = f"{r['ticker']} {name}".strip()
        news = _news_cause(r) if r.get("primary_cause") == "news" else None
        lines.append(f"  {label} {stance} → TOPIX 比 {_signed(rel)}（{cause}）" + (f": {news}" if news else ""))
    if replay is not None and replay.n:
        lines.append(
            f"■ 再実行: 同じ入力で判断が変わった割合 {_rate(replay.value)}（直近 4 週 {replay.n} 組）"
        )
    lines.extend(funnel_lines or [])
    lines.append("■ ドリフト: " + ("異常なし" if not alerts else f"{len(alerts)} 件"))
    lines.extend(f"・{describe_alert(a)}" for a in alerts)
    if version_changes:
        lines.append("■ 版の変化")
        for v in version_changes:
            changed = [f"{k} {v['from'].get(k)}→{v['to'].get(k)}" for k in v["to"] if v["from"].get(k) != v["to"].get(k)]
            lines.append(f"・{v['day']:%m/%d} #{v['report_id']}: " + "、".join(changed))
    lines.append(f"■ レポートの検査で問題: {problem_count} 件")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 実行
# ---------------------------------------------------------------------------


def run_daily(engine: Engine, today: date, notify: Notify) -> list[CheckRow]:
    """データ源の取得失敗の割合を見る。しきい値を超えた最初の日にだけ知らせる。"""
    snaps = load_snapshots(engine, today - timedelta(days=RECENT_DAYS), today)
    rows = source_failure_checks(snaps)
    newly = [r for r in rows if r.alert and not _was_alerting(engine, r.check, r.scope, today)]
    save_checks(engine, rows, today)
    if newly:
        text = "[株価分析の評価] データ源の異常\n" + "\n".join(f"・{describe_alert(r)}" for r in newly)
        if notify(text):
            _mark_notified(engine, newly, today)
    return rows


def _mark_notified(engine: Engine, rows: Iterable[CheckRow], window_end: date) -> None:
    with engine.begin() as conn:
        for r in rows:
            conn.execute(
                drift_checks.update()
                .where(and_(drift_checks.c.check == r.check, drift_checks.c.scope == r.scope,
                            drift_checks.c.window_end == window_end))
                .values(notified=True)
            )


def _version_changes(engine: Engine, start: date, end: date) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(drift_checks)
            .where(and_(drift_checks.c.check == "version_change", drift_checks.c.window_end > start,
                        drift_checks.c.window_end <= end))
            .order_by(drift_checks.c.window_end)
        ).all()
    out = []
    for r in rows:
        d = json.loads(r.detail)
        out.append({"day": r.window_end, "report_id": d["report_id"], "from": d["from"], "to": d["to"]})
    return out


def _problem_reports(engine: Engine, report_ids: list[int]) -> list[dict[str, Any]]:
    if not report_ids:
        return []
    with engine.connect() as conn:
        rows = conn.execute(select(report_checks).where(report_checks.c.report_id.in_(report_ids))).all()
    out = []
    for row in rows:
        m = dict(row._mapping)
        m["detail"] = json.loads(m["detail"]) if m.get("detail") else {}
        if problems(m):
            out.append(m)
    return out


def run_weekly(
    engine: Engine,
    today: date,
    notify: Notify,
    data: MarketData | None = None,
    enqueue: Enqueue | None = None,
) -> str:
    """週次の検査を流し、まとめを送る。外れた分析と検査で問題のあった分析を Annotation Queue に入れる。"""
    recent_start = today - timedelta(days=RECENT_DAYS)
    ref_start = recent_start - timedelta(weeks=REFERENCE_WEEKS)
    snaps = load_snapshots(engine, ref_start, today)
    week_snaps = [s for s in snaps if s["day"] > recent_start]
    window_scored = load_scored(engine, today - timedelta(weeks=ACCURACY_WEEKS), today)
    week_scored = [r for r in window_scored if r["end_date"] > recent_start]

    # replay は CheckRow を使うので、ここで読む
    from llm_eval.replay import replay_checks

    replay_rows = replay_checks(snaps, today)
    rows = [
        *mix_checks(snaps, recent_start, data, today, ref_start),
        *psi_checks(snaps, recent_start),
        *accuracy_checks(window_scored),
        *replay_rows,
    ]
    save_checks(engine, rows, today)
    alerts = [r for r in rows if r.alert]
    flagged = _problem_reports(engine, [s["report_id"] for s in week_snaps])

    text = build_summary(
        start=recent_start + timedelta(days=1),
        end=today,
        week_snaps=week_snaps,
        week_scored=week_scored,
        window_scored=window_scored,
        alerts=alerts,
        version_changes=_version_changes(engine, recent_start, today),
        problem_count=len(flagged),
        replay=replay_rows[0],
        funnel_lines=funnel.lines(funnel.summary(engine)),
    )
    if notify(text):
        _mark_notified(engine, rows, today)

    if enqueue is not None:
        snap_by_id = {s["report_id"]: s for s in week_snaps}
        for r in week_scored:
            if r.get("band_hit_80") is False:
                enqueue(r, f"band_miss:{r.get('primary_cause') or 'unknown'}")
        for c in flagged:
            snap = snap_by_id.get(c["report_id"])
            if snap is not None:
                enqueue(snap, "check:" + ",".join(problems(c)))
    return text
