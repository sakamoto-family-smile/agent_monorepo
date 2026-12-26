"""固定パネルと再実行の定期処理の中身 (PROPOSAL-0018 §4.5)。

- パネル (毎週 PANEL_TIME): `panel.json` の全銘柄を 1 件ずつ分析する。LINE には送らない (run_kind=panel)。
  再実行の対象の銘柄は、今の四半期の入力をまだ保存していなければ、この分析の入力を保存する
- 再実行 (毎週 REPLAY_TIME): 保存した入力のまま分析し直す (run_kind=replay)
- 過去の日付の分析 (llm-eval が 1 件ずつ頼む): 基準日の時点で分析する (run_kind=backfill、PROPOSAL-0020 §4.5.1)

利用者の分析を待たせすぎないよう、1 件ずつ同時実行の枠を取って順に流す。パネルと再実行は重ならない。
途中で失敗した銘柄だけを、定期処理の再試行のときに分析し直す (済んだ銘柄は週ごとにファイルに残す)。
予算切れか、続けて ``MAX_CONSECUTIVE_ERRORS`` 回失敗したら、残りは頼まない。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import config
from agents import panel as panel_mod
from models.stock import AnalysisRequest

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
RUNS_FILE = "runs.json"
KEEP_RUN_KEYS = 30
# 詳細レポートは 1 件の費用が大きいので、続けて失敗したら残りを止める
MAX_CONSECUTIVE_ERRORS = 3

# 1 回の分析を流す関数 (テストで差し替える)。report_complete まで流しきる
Runner = Callable[..., AsyncIterator[dict]]

_lock = asyncio.Lock()


def _default_runner() -> Runner:
    from agents.orchestrator import run_analysis

    return run_analysis


class RunLog:
    """週ごとに、分析を終えた銘柄を残す。再試行で済んだ銘柄を流し直さないため。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            self._data: dict[str, list[str]] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    def done(self, key: str) -> set[str]:
        return set(self._data.get(key, []))

    def mark(self, key: str, ticker: str) -> None:
        items = sorted(self.done(key) | {ticker})
        data = {**self._data, key: items}
        # 古い週は消す
        keep = sorted(data)[-KEEP_RUN_KEYS:]
        self._data = {k: data[k] for k in keep}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
        tmp.replace(self._path)


async def _run_one(runner: Runner, request: AnalysisRequest, context) -> int | None:
    from services.analysis_limiter import get_analysis_slots

    slots = get_analysis_slots()
    async with slots.slot():
        try:
            report_id = None
            async for event in runner(request, context):
                if event.get("type") == "report_complete":
                    report_id = event.get("report_id")
        except Exception:
            slots.record_result(ok=False)
            raise
        slots.record_result(ok=report_id is not None)
    return report_id


async def _run_members(
    kind: str,
    members: Sequence[panel_mod.PanelMember],
    make_context: Callable[[panel_mod.PanelMember], object],
    *,
    runner: Runner,
    log: RunLog,
    key: str,
) -> tuple[int, list[str]]:
    """まだ済んでいない銘柄を順に分析し、(済んだ件数, 失敗した銘柄) を返す。止めた残りも失敗に数える。"""
    from agents.orchestrator import LLMBudgetExceededError

    pending = [m for m in members if m.ticker not in log.done(key)]
    failed: list[str] = []
    ran = 0
    consecutive = 0
    for i, member in enumerate(pending):
        out_of_budget = False
        try:
            # 古い保存入力は PDF の変換に数秒かかるので、別スレッドで読む
            context = await asyncio.to_thread(make_context, member)
            report_id = await _run_one(runner, AnalysisRequest(query=member.ticker), context)
        except Exception as exc:
            logger.exception("%s analysis failed: %s", kind, member.ticker)
            report_id = None
            out_of_budget = isinstance(exc, LLMBudgetExceededError)
        if report_id is not None:
            log.mark(key, member.ticker)
            ran += 1
            consecutive = 0
            continue
        failed.append(member.ticker)
        consecutive += 1
        if out_of_budget or consecutive >= MAX_CONSECUTIVE_ERRORS:
            rest = [m.ticker for m in pending[i + 1 :]]
            logger.error("%s: 残りの %d 銘柄を止めます (%s)", kind, len(rest), "予算切れ" if out_of_budget else "連続失敗")
            failed.extend(rest)
            break
    return ran, failed


def _run_key(kind: str, today: date) -> str:
    """週ごとのキー。再試行が翌日にずれても同じ週なら済んだ銘柄を飛ばす。"""
    year, week, _ = today.isocalendar()
    return f"{kind}:{year}-W{week:02d}"


async def run_panel(
    *, today: date | None = None, runner: Runner | None = None, panel: panel_mod.Panel | None = None
) -> dict:
    """固定パネルの全銘柄を分析する。1 件でも失敗したら最後に例外を出す (済んだ銘柄は再試行で飛ばす)。"""
    from agents.orchestrator import AnalysisContext

    s = config.settings
    today = today or datetime.now(JST).date()
    panel = panel or panel_mod.load_panel(s.panel_path)
    runner = runner or _default_runner()
    root = s.resolved_panel_snapshot_dir
    key = _run_key("panel", today)

    def make_context(member: panel_mod.PanelMember) -> AnalysisContext:
        return AnalysisContext(
            run_kind="panel",
            panel_version=panel.version,
            company_name=member.name,
            gateway_key=s.panel_llm_gateway_key or None,
            capture_snapshot=member.replay and panel_mod.needs_snapshot(root, member.ticker, today),
        )

    async with _lock:
        # 待っている間に別の処理が書き足すので、ロックを取ってから読む
        log = RunLog(Path(root) / RUNS_FILE)
        ran, failed = await _run_members("panel", panel.members, make_context, runner=runner, log=log, key=key)
    summary = {"version": panel.version, "ran": ran, "failed": failed}
    logger.info("panel run: %s", summary)
    if failed:
        raise RuntimeError(f"固定パネル: {len(failed)} 銘柄の分析に失敗しました ({', '.join(failed)})")
    return summary


async def run_replay(
    *, today: date | None = None, runner: Runner | None = None, panel: panel_mod.Panel | None = None
) -> dict:
    """保存した入力のまま、再実行の対象の銘柄を分析し直す。入力をまだ保存していない銘柄は飛ばす。"""
    from agents.orchestrator import AnalysisContext

    s = config.settings
    today = today or datetime.now(JST).date()
    panel = panel or panel_mod.load_panel(s.panel_path)
    runner = runner or _default_runner()
    root = s.resolved_panel_snapshot_dir
    key = _run_key("replay", today)

    async with _lock:
        log = RunLog(Path(root) / RUNS_FILE)
        uris = {m.ticker: panel_mod.latest_snapshot_uri(root, m.ticker) for m in panel.replay_members}
        skipped = [t for t, uri in uris.items() if uri is None and t not in log.done(key)]

        def make_context(member: panel_mod.PanelMember) -> AnalysisContext:
            return AnalysisContext(
                run_kind="replay",
                panel_version=panel.version,
                company_name=member.name,
                gateway_key=s.panel_llm_gateway_key or None,
                replay=panel_mod.load_snapshot(uris[member.ticker]),
            )

        members = [m for m in panel.replay_members if uris[m.ticker] is not None]
        ran, failed = await _run_members("replay", members, make_context, runner=runner, log=log, key=key)
    summary = {"version": panel.version, "ran": ran, "skipped": skipped, "failed": failed}
    logger.info("replay run: %s", summary)
    if failed:
        raise RuntimeError(f"再実行: {len(failed)} 銘柄の分析に失敗しました ({', '.join(failed)})")
    return summary


async def run_backfill_one(ticker: str, as_of: date, company_name: str | None = None, *, runner: Runner | None = None) -> int | None:
    """1 銘柄を基準日 ``as_of`` の時点で分析し、レポートの ID を返す (失敗なら None)。

    パネル・再実行と重ならないように同じロックを取り、パネル用の gateway のキーで流す。
    """
    from agents.orchestrator import AnalysisContext

    s = config.settings
    runner = runner or _default_runner()
    context = AnalysisContext(
        run_kind="backfill",
        company_name=company_name,
        gateway_key=s.panel_llm_gateway_key or None,
        as_of=as_of,
    )
    async with _lock:
        return await _run_one(runner, AnalysisRequest(query=ticker), context)
