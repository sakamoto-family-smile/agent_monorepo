"""backend 内の定期処理 (PROPOSAL-0013 §3.3)。

ローカル常駐では SQLite に書くプロセスを backend の 1 つに限るため、日次ジョブを launchd ではなく
ここで動かす (security-platform の各サービスが `serve` で内部スケジュールを持つのと同じ形)。
GCP では Cloud Run Job + Scheduler を使うので、どのジョブも既定は無効。

ジョブ:
- edinet_index  毎日 EDINET_SCHEDULE_TIME (JST)。EDINET の書類一覧を rolling 窓で upsert
- backup        毎日 BACKUP_TIME (JST)。SQLite を data/backups に世代保存
- health        HEALTH_CHECK_INTERVAL_SECONDS ごと。監視項目を見て、変化があれば管理者に LINE
- panel         毎週 PANEL_WEEKDAY の PANEL_TIME (JST)。固定パネルの分析 (PROPOSAL-0018 §4.5)
- replay        毎週 PANEL_WEEKDAY の REPLAY_TIME (JST)。保存した入力での再実行
- screen_stage1 毎日 SCREEN_STAGE1_TIME (JST)。日本株 約 1000 銘柄の段 1 の点数を保存 (PROPOSAL-0020)
- fundamentals  毎日 FUNDAMENTALS_TIME (JST)。段 1 の版 2 に使う決算の数字を EDINET から読む (PROPOSAL-0020 PR3)
- screen_stage2 毎週 SCREEN_STAGE2_WEEKDAY の SCREEN_STAGE2_TIME (JST)。段 1 の上位と対照を軽い LLM で点数付け (PR4)
- screen_stage3 毎週 SCREEN_STAGE3_WEEKDAY の SCREEN_STAGE3_TIME (JST)。段 2 の上位と対照を詳細レポートで分析 (PR5)
- weekly_picks  毎週 SCREEN_STAGE3_WEEKDAY の WEEKLY_PICKS_TIME (JST)。段 3 の上位を「今週の注目銘柄」として送る (PR6)
- watchlist_alert 毎週 WATCHLIST_ALERT_WEEKDAY の WATCHLIST_ALERT_TIME (JST)。マイリストの段 1 の順位の急変を分析して送る (PR6)

日次ジョブは再起動をまたいで最終成功時刻を SCHEDULER_STATE_PATH に残し、止まっている間に
過ぎた回は起動後すぐ 1 回実行する。失敗したら RETRY_DELAY 後にやり直す。
詳細レポートを流すジョブは費用がかかるので、やり直しは 1 回の予定につき COSTLY_JOB_RETRIES 回まで。
この回数も SCHEDULER_STATE_PATH の "failures" に残す (すぐ流し直したいときは、その行を消して再起動する)。
成否は Healthchecks.io に `stock-<job>` で ping する (health は `stock-backend` の生存 ping も送る)。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

import config
from services.healthcheck_ping import Pinger, make_pinger

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
RETRY_DELAY = timedelta(hours=1)
COSTLY_JOB_RETRIES = 2
_FAILURES = "failures"  # 状態ファイルの中のキー (ジョブ名と重ならないこと)
STARTUP_DELAY = timedelta(seconds=30)  # 起動直後の DB 初期化・migration と重ならないよう少し待つ


@dataclass(frozen=True)
class Job:
    name: str
    run: Callable[[], Awaitable[None]]
    daily_at: time | None = None  # JST
    interval: timedelta | None = None
    writes_db: bool = False
    weekday: int | None = None  # daily_at と組で毎週 (0=月 … 6=日)
    # Healthchecks.io は自動作成した check の周期が 1 日なので、毎週のジョブは ping しない
    ping: bool = True
    max_retries: int | None = None  # 1 回の予定につきやり直す回数。None なら次の予定まで続ける


def parse_hhmm(value: str) -> time:
    hh, _, mm = value.partition(":")
    return time(int(hh), int(mm))


class SchedulerState:
    """日次ジョブの最終成功時刻 (UTC ISO) と、やり直しに上限があるジョブの失敗を JSON ファイルに残す。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, Any] = {}
        if path.exists():
            try:
                self._data = dict(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, OSError):
                logger.warning("scheduler state is unreadable; starting fresh (%s)", path)

    def last_success(self, job: str) -> datetime | None:
        raw = self._data.get(job)
        return datetime.fromisoformat(raw) if raw else None

    def record_success(self, job: str, at: datetime) -> None:
        self._write({**self._data, job: at.isoformat()})

    def failures(self) -> dict[str, tuple[datetime, int]]:
        """ジョブごとの (最後に失敗した時刻, 今の予定での回数)。"""
        raw = self._data.get(_FAILURES) or {}
        return {job: (datetime.fromisoformat(f["at"]), int(f["count"])) for job, f in raw.items()}

    def record_failure(self, job: str, at: datetime, count: int) -> None:
        failures = {**(self._data.get(_FAILURES) or {}), job: {"at": at.isoformat(), "count": count}}
        self._write({**self._data, _FAILURES: failures})

    def clear_failure(self, job: str) -> None:
        failures = self._data.get(_FAILURES) or {}
        if job in failures:
            self._write({**self._data, _FAILURES: {k: v for k, v in failures.items() if k != job}})

    def _write(self, data: dict[str, Any]) -> None:
        self._data = data
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        tmp.replace(self._path)


def next_daily_run(
    now: datetime,
    at: time,
    last_success: datetime | None,
    last_failure: datetime | None = None,
) -> datetime:
    """次に実行する時刻 (UTC)。直近の予定時刻より後に成功していなければ、すぐ (または再試行時刻に)。"""
    local_now = now.astimezone(JST)
    upcoming = datetime.combine(local_now.date(), at, tzinfo=JST)
    if upcoming <= local_now:
        upcoming += timedelta(days=1)
    previous = upcoming - timedelta(days=1)
    if last_success is None or last_success < previous:
        if last_failure is not None and last_failure >= previous:
            return min(last_failure + RETRY_DELAY, upcoming.astimezone(UTC))
        return now
    return upcoming.astimezone(UTC)


def next_weekly_run(
    now: datetime,
    weekday: int,
    at: time,
    last_success: datetime | None,
    last_failure: datetime | None = None,
) -> datetime:
    """毎週 weekday の at に流すジョブの次の時刻 (UTC)。直近の予定時刻より後に成功していなければすぐ。

    一度も成功していないとき (有効にした直後) は、次の予定時刻まで待つ。週の途中に有効にしても、
    その場でパネルを流さない (基準日が金曜の終値にそろわなくなるため)。
    """
    local_now = now.astimezone(JST)
    days_ahead = (weekday - local_now.weekday()) % 7
    upcoming = datetime.combine(local_now.date() + timedelta(days=days_ahead), at, tzinfo=JST)
    if upcoming <= local_now:
        upcoming += timedelta(days=7)
    previous = upcoming - timedelta(days=7)
    if last_failure is not None and last_failure >= previous and (last_success is None or last_success < previous):
        return min(last_failure + RETRY_DELAY, upcoming.astimezone(UTC))
    if last_success is not None and last_success < previous:
        return now
    return upcoming.astimezone(UTC)


def _next_slot(job: Job, now: datetime) -> datetime:
    """``now`` より後の、最初の予定時刻 (UTC)。"""
    assert job.daily_at is not None
    if job.weekday is not None:
        return next_weekly_run(now, job.weekday, job.daily_at, now)
    return next_daily_run(now, job.daily_at, now)


class Scheduler:
    def __init__(
        self,
        jobs: list[Job],
        *,
        state: SchedulerState,
        ping: Pinger | None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._jobs = jobs
        self._state = state
        self._ping = ping
        self._clock = clock
        self._db_lock = asyncio.Lock()
        saved = state.failures()
        self._last_failure: dict[str, datetime] = {job: at for job, (at, _) in saved.items()}
        self._failures: dict[str, int] = {job: n for job, (_, n) in saved.items()}  # 今の予定で続けて失敗した回数
        self._tasks: list[asyncio.Task] = []

    @property
    def state(self) -> SchedulerState:
        return self._state

    async def run_job(self, job: Job) -> bool:
        started = self._clock()
        if job.max_retries is not None:
            # 途中でプロセスごと落ちても 1 回と数えるよう、先に失敗として残し、成功したら消す
            self._record_failure(job, started)
            self._state.record_failure(job.name, started, self._failures[job.name])
        try:
            if job.writes_db:
                async with self._db_lock:
                    await job.run()
            else:
                await job.run()
            ok = True
        except Exception:
            logger.exception("scheduled job failed: %s", job.name)
            ok = False
        if ok:
            self._last_failure.pop(job.name, None)
            self._failures.pop(job.name, None)
            self._state.clear_failure(job.name)
            if job.daily_at is not None:
                self._state.record_success(job.name, started)
        elif job.max_retries is None:
            self._record_failure(job, started)
        elif self._failures[job.name] > job.max_retries:
            logger.error("scheduled job gave up until the next slot: %s", job.name)
        if self._ping is not None and job.ping:
            await self._ping(job.name, ok)
        return ok

    def _record_failure(self, job: Job, started: datetime) -> None:
        previous = self._last_failure.get(job.name)
        # 前の失敗のあとに次の予定時刻を迎えていれば、新しい予定として数え直す
        same_slot = previous is not None and (
            job.daily_at is None or _next_slot(job, previous) == _next_slot(job, started)
        )
        count = self._failures.get(job.name, 0) + 1 if same_slot else 1
        self._failures[job.name] = count
        self._last_failure[job.name] = started

    def next_run(self, job: Job, now: datetime) -> datetime:
        last_failure = self._last_failure.get(job.name)
        if (
            job.max_retries is not None
            and last_failure is not None
            and self._failures.get(job.name, 0) > job.max_retries
        ):
            # 失敗した回の次の予定。流している間に過ぎていれば、すぐ流す
            return max(now, _next_slot(job, last_failure))
        if job.daily_at is not None and job.weekday is not None:
            return next_weekly_run(
                now,
                job.weekday,
                job.daily_at,
                self._state.last_success(job.name),
                self._last_failure.get(job.name),
            )
        if job.daily_at is not None:
            return next_daily_run(
                now, job.daily_at, self._state.last_success(job.name), self._last_failure.get(job.name)
            )
        assert job.interval is not None
        return now + job.interval

    async def _loop(self, job: Job) -> None:
        # 一定間隔のジョブ (health) は 1 周期待ってから始める。起動直後の取りこぼし分の日次ジョブ
        # (backup など) が先に終わるので、「成功の記録なし」と誤って知らせない
        await asyncio.sleep(STARTUP_DELAY.total_seconds())
        while True:
            now = self._clock()
            due = self.next_run(job, now)
            await asyncio.sleep(max(0.0, (due - now).total_seconds()))
            await self.run_job(job)

    def start(self) -> None:
        for job in self._jobs:
            logger.info("scheduled job enabled: %s", job.name)
            self._tasks.append(asyncio.create_task(self._loop(job), name=f"scheduler-{job.name}"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []


# ---------------------------------------------------------------------------
# ジョブの中身
# ---------------------------------------------------------------------------


async def _edinet_index_job() -> None:
    from batch.edinet_index_etl import _resolve_target_dates, run

    dates = _resolve_target_dates(
        rolling_days=config.settings.edinet_daily_window_days, from_date=None, to_date=None
    )
    summary = await run(dates)
    logger.info("EDINET index job: %s", summary)
    if summary["failed_days"]:
        raise RuntimeError(f"EDINET index: {summary['failed_days']} 日分の取得に失敗しました")


async def _screen_stage1_job() -> None:
    from agents.screening.stage1 import run_stage1

    logger.info("screen stage1 job: %s", await run_stage1())


async def _fundamentals_job() -> None:
    from agents.screening.fundamentals import run_nightly

    logger.info("fundamentals job: %s", await run_nightly())


async def _screen_stage2_job() -> None:
    from agents.screening.llm_screen import run_stage2

    logger.info("screen stage2 job: %s", await run_stage2())


async def _screen_stage3_job() -> None:
    from agents.screening.stage3 import run_stage3

    logger.info("screen stage3 job: %s", await run_stage3())


async def _weekly_picks_job() -> None:
    """段 3 の新しい回を「今週の注目銘柄」として送る。まだなければ例外にして 1 時間後にやり直す。

    送った回は SCHEDULER_STATE とは別に残し、同じ回を 2 度送らない。
    """
    from agents.screening import delivery
    from services import line_handler
    from services.line_client import get_line_bot_client

    if not config.settings.screen_stage3_enabled:
        logger.warning("weekly picks: SCREEN_STAGE3_ENABLED=false なので送りません")
        return
    picks = await delivery.weekly_picks()
    if picks is None or not picks.picks:
        raise RuntimeError("今週の注目銘柄: 段 3 の新しい回がまだありません")
    sent_path = Path(config.settings.data_dir) / "weekly_picks_sent.json"
    try:
        last_sent = json.loads(sent_path.read_text(encoding="utf-8")).get("run_id")
    except (OSError, ValueError):
        last_sent = None
    if last_sent == picks.run_id:
        logger.info("weekly picks: run %s was already sent", picks.run_id)
        return
    client = get_line_bot_client()
    if client is None:
        raise RuntimeError("今週の注目銘柄: LINE が設定されていません")
    deps = line_handler.HandlerDeps(line_client=client, schedule_background=lambda f: None)
    n = await line_handler.push_weekly_picks(deps, picks)
    if n == 0:
        raise RuntimeError("今週の注目銘柄: だれにも送れませんでした")
    sent_path.parent.mkdir(parents=True, exist_ok=True)
    sent_path.write_text(json.dumps({"run_id": picks.run_id, "base_date": picks.base_date}), encoding="utf-8")
    logger.info("weekly picks: sent run %s to %d users", picks.run_id, n)


async def _watchlist_alert_job() -> None:
    from agents.screening.watch import run_watchlist_alerts

    logger.info("watchlist alert job: %s", await run_watchlist_alerts())


async def _backup_job() -> None:
    from services.backup import run_backup

    await run_backup()


async def _panel_job() -> None:
    from services.panel_runner import run_panel

    await run_panel()


async def _replay_job() -> None:
    from services.panel_runner import run_replay

    await run_replay()


def _make_health_job(scheduler_ref: list[Scheduler], ping: Pinger | None) -> Callable[[], Awaitable[None]]:
    from services.analysis_limiter import get_analysis_slots
    from services.health_monitor import HealthMonitor, collect_checks
    from services.line_client import get_line_bot_client

    async def notify(text: str) -> None:
        client = get_line_bot_client()
        if client is None:
            logger.warning("LINE is not configured; health notice was not sent")
            return
        for user_id in config.settings.health_notify_user_id_list:
            await client.push_text(to=user_id, text=text)

    monitor = HealthMonitor(notify)

    async def health_job() -> None:
        if ping is not None:
            await ping("backend", True)  # 生存 ping: 途絶えたら Mac / Docker / backend の停止
        async with httpx.AsyncClient() as client:
            checks = await collect_checks(
                now=datetime.now(UTC),
                last_success=scheduler_ref[0].state.last_success,
                consecutive_failures=get_analysis_slots().consecutive_failures,
                client=client,
            )
        await monitor.observe(checks)
        failed = [c for c in checks if not c.ok]
        if failed:
            raise RuntimeError("監視項目に異常があります: " + ", ".join(c.key for c in failed))

    return health_job


def build_scheduler() -> Scheduler | None:
    """設定で有効なジョブだけを持つ Scheduler を作る。1 つも無ければ None。"""
    s = config.settings
    ping = make_pinger(s.healthcheck_ping_base)
    ref: list[Scheduler] = []
    jobs: list[Job] = []
    if s.edinet_schedule_enabled:
        jobs.append(Job("edinet_index", _edinet_index_job, daily_at=parse_hhmm(s.edinet_schedule_time), writes_db=True))
    if s.backup_enabled:
        jobs.append(Job("backup", _backup_job, daily_at=parse_hhmm(s.backup_time), writes_db=True))
    if s.panel_enabled:
        jobs.append(
            Job(
                "panel",
                _panel_job,
                daily_at=parse_hhmm(s.panel_time),
                weekday=s.panel_weekday,
                ping=False,
                max_retries=COSTLY_JOB_RETRIES,
            )
        )
    if s.replay_enabled:
        jobs.append(
            Job(
                "replay",
                _replay_job,
                daily_at=parse_hhmm(s.replay_time),
                weekday=s.panel_weekday,
                ping=False,
                max_retries=COSTLY_JOB_RETRIES,
            )
        )
    if s.screen_stage1_enabled:
        # 株価の取得に数分かかるので DB のロックは取らない (書き込みは最後の短いトランザクションだけ)
        jobs.append(Job("screen_stage1", _screen_stage1_job, daily_at=parse_hhmm(s.screen_stage1_time)))
    if s.screen_fundamentals_enabled:
        # EDINET の取得に数十分かかるので DB のロックは取らない (書き込みは 1 通ずつの短いトランザクション)
        jobs.append(Job("fundamentals", _fundamentals_job, daily_at=parse_hhmm(s.fundamentals_time)))
    if s.screen_stage2_enabled:
        # 軽い LLM を 100 件ほど順に呼ぶので 1 時間近くかかる。DB の書き込みは最後の短いトランザクションだけ
        jobs.append(
            Job(
                "screen_stage2",
                _screen_stage2_job,
                daily_at=parse_hhmm(s.screen_stage2_time),
                weekday=s.screen_stage2_weekday,
                ping=False,
            )
        )
    if s.screen_stage3_enabled:
        # 詳細レポートを 15 件ほど順に流すので 1 時間を超える。固定パネル・再実行とは同じロックで重ならない
        jobs.append(
            Job(
                "screen_stage3",
                _screen_stage3_job,
                daily_at=parse_hhmm(s.screen_stage3_time),
                weekday=s.screen_stage3_weekday,
                ping=False,
                max_retries=COSTLY_JOB_RETRIES,
            )
        )
    if s.weekly_picks_user_id_list:
        jobs.append(
            Job(
                "weekly_picks",
                _weekly_picks_job,
                daily_at=parse_hhmm(s.weekly_picks_time),
                weekday=s.screen_stage3_weekday,
                ping=False,
            )
        )
    if s.watchlist_alert_enabled:
        # 詳細レポートを数件流す。利用者の分析と同じ同時実行の枠を使う
        jobs.append(
            Job(
                "watchlist_alert",
                _watchlist_alert_job,
                daily_at=parse_hhmm(s.watchlist_alert_time),
                weekday=s.watchlist_alert_weekday,
                ping=False,
            )
        )
    if s.health_check_enabled:
        jobs.append(
            Job("health", _make_health_job(ref, ping), interval=timedelta(seconds=s.health_check_interval_seconds))
        )
    if not jobs:
        return None
    scheduler = Scheduler(jobs, state=SchedulerState(Path(s.scheduler_state_path)), ping=ping)
    ref.append(scheduler)
    return scheduler


_scheduler: Scheduler | None = None


async def start_scheduler() -> None:
    global _scheduler
    _scheduler = build_scheduler()
    if _scheduler is None:
        logger.info("scheduler disabled (no scheduled jobs enabled)")
        return
    _scheduler.start()


async def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        await _scheduler.stop()
        _scheduler = None


__all__ = [
    "Job",
    "Scheduler",
    "SchedulerState",
    "build_scheduler",
    "next_daily_run",
    "next_weekly_run",
    "parse_hhmm",
    "start_scheduler",
    "stop_scheduler",
]
