"""llm-eval の入口。

    llm-eval serve         # 常駐: 取り込み (毎時) と採点 (毎日 EVAL_SCORE_TIME JST)
    llm-eval ingest        # 1 回だけ取り込む
    llm-eval score         # 1 回だけ採点し、Langfuse に送る
    llm-eval daily         # 毎日の検査 (データ源の取得失敗・取り込み/採点の途絶) を 1 回だけ流す
    llm-eval weekly        # 週次の検査とまとめを 1 回だけ流す (--date で期間の終わりを指定)
    llm-eval news-causes   # 要因が不明な外れを、エージェントにニュースで調べてもらう (1 回だけ)
    llm-eval calibrate-k   # 中立の幅の k を固定パネルの過去データから決める (結果を表示するだけ)
    llm-eval summary       # 採点済みの件数と的中率 (Wilson の 95% 信頼区間つき)
    llm-eval screen        # 絞り込みの点数 (PROPOSAL-0020) を 1 回だけ取り込み、期日の来た週の回を採点する
    llm-eval screen-summary  # 絞り込みの段ごとの週の IC などのまとめ (段 2 は段 1 への上乗せも)
    llm-eval backtest-screen # 段 1 の過去の検証 (--years 10 --universe 1000。日足は DB に保存して取り直さない。
                             # --version s1-v2 で決算の因子を足した版、--fundamentals-only で決算の数字のある銘柄だけ)
    llm-eval sim           # 仮想売買 (PROPOSAL-0019) を最初から計算し直す (--since で登録前からの参考の計算。保存しない)
    llm-eval backfill      # 学習の締め切りより後の期間を当時の日付で分析させる (BACKFILL_FROM / BACKFILL_MAX)
    llm-eval fast-summary  # 5 営業日の判断・個別部分・候補の中での比較のまとめ (前向きと backfill を分ける)
    llm-eval funnel-summary  # 段ごとの上乗せ (段 2 − 段 1、段 3 − 段 2) の常に有効な区間と、負けていないかの判定
"""

from __future__ import annotations

import argparse
import json
import logging
import time as time_mod
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.engine import Engine

from llm_eval import (
    backfill,
    backtest,
    calibrate,
    fast_eval,
    funnel,
    ingest,
    langfuse,
    metrics,
    news_cause,
    notify,
    scoring,
    screening,
    weekly,
)
from llm_eval.config import Settings
from llm_eval.db import make_engine, outcomes, report_snapshots
from llm_eval.prices import YFinanceData
from llm_eval.sim import run as sim_run
from llm_eval.sim.config import SimSettings

log = logging.getLogger("llm_eval")

LAST_SCORE_KEY = "score:last_run_date"
LAST_WEEKLY_KEY = "weekly:last_run_date"
HISTORY_YEARS = 4
# 取り込み・採点がこの日数続けて成功しなければ知らせる
OUTAGE_DAYS = 3
OUTAGE_JOBS = {"ingest": "取り込み (エージェントの内部 API)", "score": "採点 (株価の取得)"}


def make_notifier(settings: Settings):
    """LINE に送る関数と、閉じるべき HTTP クライアント (なければ None) を返す。"""
    if not settings.notify_enabled or not settings.agent_api_token:
        return notify.log_notifier, None
    client = ingest.agent_client(settings.agent_api_url, settings.agent_api_token)
    return notify.agent_notifier(client), client


def run_ingest(settings: Settings, engine: Engine) -> int:
    if not settings.agent_api_token:
        log.warning("AGENT_API_TOKEN is not set; skip ingest")
        return 0
    with ingest.agent_client(settings.agent_api_url, settings.agent_api_token) as client:
        n = ingest.ingest(engine, client)
    ingest.set_state(engine, "ingest:last_success", datetime.now(UTC).isoformat())
    send, client = make_notifier(settings)
    try:
        notify.notify_report_problems(engine, send)
    finally:
        if client is not None:
            client.close()
    return n


def run_score(settings: Settings, engine: Engine) -> dict:
    if not settings.scoring_enabled:
        log.info("EVAL_SCORING_ENABLED=false; skip scoring")
        return {}
    data = YFinanceData(history_start=date.today() - timedelta(days=365 * HISTORY_YEARS), engine=engine)
    counts = scoring.score_due(engine, data, settings.neutral_k)
    if counts.get("error") and not counts.get("scored"):
        # 1 件も採点できず失敗だけなら、株価が取れていないとみなす (最終成功時刻を進めない)
        log.warning("scoring failed for all due reports: %s", counts)
        return counts
    counts["short"] = run_fast_score(engine, data, settings.neutral_k)
    if settings.news_cause_enabled:
        counts["news_cause"] = run_news_causes(settings, engine)
    if settings.langfuse_enabled and settings.langfuse_public_key:
        with langfuse.langfuse_client(
            settings.langfuse_host, settings.langfuse_public_key, settings.langfuse_secret_key
        ) as client:
            counts["langfuse_sent"] = langfuse.post_pending(engine, client)
    ingest.set_state(engine, "score:last_success", datetime.now(UTC).isoformat())
    return counts


def run_fast_score(engine: Engine, data, k: float) -> dict:
    """5 営業日の判断の採点と、EVAL_RESID_ENABLED なら個別部分の計算 (PROPOSAL-0020 §4.5)。"""
    out = fast_eval.score_short_due(engine, data, k)
    if fast_eval.resid_enabled():
        _, sectors, _ = jpx_listing()
        out["resid"] = fast_eval.score_resid_due(
            engine, lambda t, s, e: backtest.load_bars(engine, t, s, e), sectors
        )
    return out


def jpx_listing():
    """JPX の上場銘柄一覧 (銘柄, 業種, 名前)。"""
    import pandas as pd
    from stock_factors import read_jpx_list

    _, listings = read_jpx_list(backtest.fetch_jpx_list())
    sectors = pd.Series({x.ticker: x.sector33 for x in listings})
    names = pd.Series({x.ticker: x.name for x in listings})
    return listings, sectors, names


def run_backfill(settings: Settings, engine: Engine) -> dict:
    if not settings.agent_api_token:
        return {"error": "AGENT_API_TOKEN is not set"}
    bf = backfill.BackfillSettings.from_env()
    try:
        backfill.validate(bf)
    except ValueError as exc:
        return {"error": str(exc)}
    _, sectors, names = jpx_listing()
    with ingest.agent_client(settings.agent_api_url, settings.agent_api_token) as client:
        return backfill.run_backfill(
            engine, client, bf, datetime.now(scoring.JST).date(),
            lambda t, s, e: backtest.load_bars(engine, t, s, e), sectors, names,
        )


def run_news_causes(settings: Settings, engine: Engine) -> dict:
    if not settings.agent_api_token:
        log.warning("AGENT_API_TOKEN is not set; skip news causes")
        return {}
    with ingest.agent_client(settings.agent_api_url, settings.agent_api_token) as client:
        return news_cause.run(engine, client, settings.news_cause_max)


def check_outages(engine: Engine, now: datetime, send, jobs: dict[str, str] | None = None) -> list[str]:
    """取り込み・採点が OUTAGE_DAYS 日以上成功していなければ知らせる。途絶えている間は 1 度だけ。

    1 度も成功していない処理は、監視を始めた時刻 (最初にここを通った時刻) から数える。
    """
    stale = []
    for job, label in (OUTAGE_JOBS if jobs is None else jobs).items():
        raw = ingest.get_state(engine, f"{job}:last_success")
        flag = f"alert:outage:{job}"
        if raw:
            last = datetime.fromisoformat(raw)
        else:
            since_raw = ingest.get_state(engine, f"{job}:watch_since")
            if not since_raw:
                ingest.set_state(engine, f"{job}:watch_since", now.isoformat())
                continue
            last = None
        reference = last or datetime.fromisoformat(ingest.get_state(engine, f"{job}:watch_since"))
        if now - reference < timedelta(days=OUTAGE_DAYS):
            ingest.set_state(engine, flag, "")
            continue
        if ingest.get_state(engine, flag):
            continue
        since = last.astimezone(scoring.JST).strftime("%m/%d %H:%M") if last else "なし"
        stale.append(f"・{label}が {OUTAGE_DAYS} 日以上成功していません（最後の成功 {since}）")
        ingest.set_state(engine, flag, now.isoformat())
    if stale:
        send("[株価分析の評価] 処理の途絶\n" + "\n".join(stale))
    return stale


def run_daily(settings: Settings, engine: Engine) -> dict:
    send, client = make_notifier(settings)
    try:
        today = datetime.now(scoring.JST).date()
        rows = weekly.run_daily(engine, today, send)
        jobs = {k: v for k, v in OUTAGE_JOBS.items() if k != "score" or settings.scoring_enabled}
        if not settings.agent_api_token:
            jobs.pop("ingest", None)  # トークン未設定のあいだは取り込みを止めている
        stale = check_outages(engine, datetime.now(UTC), send, jobs)
    finally:
        if client is not None:
            client.close()
    return {"source_failure": {r.check: r.value for r in rows}, "outages": len(stale)}


def run_weekly(settings: Settings, engine: Engine, today: date | None = None) -> str:
    today = today or datetime.now(scoring.JST).date()
    data = YFinanceData(history_start=today - timedelta(days=120))
    send, client = make_notifier(settings)
    lf = None
    try:
        enqueue = None
        if settings.langfuse_enabled and settings.langfuse_public_key and settings.annotation_queue:
            lf = langfuse.langfuse_client(
                settings.langfuse_host, settings.langfuse_public_key, settings.langfuse_secret_key
            )
            queue_id = langfuse.ensure_queue(lf, settings.annotation_queue)
            if queue_id:
                enqueue = langfuse.queue_enqueuer(engine, lf, queue_id)
        return weekly.run_weekly(engine, today, send, data=data, enqueue=enqueue)
    finally:
        for c in (client, lf):
            if c is not None:
                c.close()


def run_screen(settings: Settings, engine: Engine) -> dict:
    """絞り込みの点数の取り込みと採点 (PROPOSAL-0020)。EVAL_SCREEN_ENABLED のときだけ。"""
    if not screening.ScreenSettings.from_env().enabled:
        return {}
    client = (
        ingest.agent_client(settings.agent_api_url, settings.agent_api_token) if settings.agent_api_token else None
    )
    try:
        return screening.run_daily(engine, client, datetime.now(scoring.JST).date())
    finally:
        if client is not None:
            client.close()


def run_sim(settings: Settings, engine: Engine) -> dict:
    """仮想売買 (PROPOSAL-0019)。EVAL_SIM_ENABLED のときだけ、採点の後に流す。"""
    sim = SimSettings.from_env()
    if not sim.enabled:
        return {}
    return sim_run.run(engine, sim)


def summary(engine: Engine) -> dict:
    with engine.connect() as conn:
        rows = [
            dict(r._mapping)
            for r in conn.execute(
                select(report_snapshots.c.run_kind, outcomes)
                .join(outcomes, outcomes.c.report_id == report_snapshots.c.report_id)
                # 過去の日付の分析は前向きの分析と分けて fast-summary で見る
                .where(report_snapshots.c.run_kind != "backfill")
            )
        ]
    out: dict = {"scored": len(rows)}
    for name in ("hit_rel", "hit_abs", "hit_idio", "band_hit_80", "band_hit_50"):
        vals = [r[name] for r in rows if r[name] is not None]
        lo, hi = metrics.wilson_interval(sum(vals), len(vals))
        out[name] = {"n": len(vals), "rate": (sum(vals) / len(vals)) if vals else None, "ci95": [lo, hi]}
    bm = [r for r in rows if r["brier_model"] is not None]
    if bm:
        out["brier_skill"] = 1 - sum(r["brier_model"] for r in bm) / sum(r["brier_base"] for r in bm)
    cr = [r for r in rows if r["crps_model"] is not None]
    if cr:
        out["crps_skill"] = 1 - sum(r["crps_model"] for r in cr) / sum(r["crps_base"] for r in cr)
    return out


def serve(settings: Settings, engine: Engine) -> None:
    """取り込みを毎時、採点と毎日の検査を毎日決まった時刻、週次まとめを毎週決まった曜日・時刻 (JST) に流す。"""
    hh, mm = (int(x) for x in settings.score_time.split(":"))
    wh, wm = (int(x) for x in settings.weekly_time.split(":"))
    next_ingest = 0.0
    while True:
        now = time_mod.time()
        if now >= next_ingest:
            _safely("ingest", run_ingest, settings, engine)
            next_ingest = now + settings.ingest_interval_min * 60
        local = datetime.now(scoring.JST)
        today = local.date().isoformat()
        if (local.hour, local.minute) >= (hh, mm) and ingest.get_state(engine, LAST_SCORE_KEY) != today:
            _safely("ingest", run_ingest, settings, engine)
            _safely("score", run_score, settings, engine)
            _safely("daily", run_daily, settings, engine)
            _safely("screen", run_screen, settings, engine)
            _safely("sim", run_sim, settings, engine)
            ingest.set_state(engine, LAST_SCORE_KEY, today)
        if (
            local.weekday() == settings.weekly_weekday
            and (local.hour, local.minute) >= (wh, wm)
            and ingest.get_state(engine, LAST_WEEKLY_KEY) != today
        ):
            _safely("weekly", run_weekly, settings, engine)
            ingest.set_state(engine, LAST_WEEKLY_KEY, today)
        time_mod.sleep(60)


def _safely(name: str, fn, *args) -> None:
    try:
        log.info("%s: %s", name, fn(*args))
    except Exception:
        log.exception("%s failed", name)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="llm-eval")
    parser.add_argument(
        "command",
        choices=[
            "serve", "ingest", "score", "daily", "weekly", "news-causes", "calibrate-k", "summary",
            "screen", "screen-summary", "backtest-screen",
            "sim",
            "backfill", "fast-summary", "funnel-summary",
        ],
    )
    parser.add_argument("--date", type=date.fromisoformat, help="weekly: 期間の終わりの日 (JST)")
    parser.add_argument("--years", type=int, default=10, help="backtest-screen: 検証する年数")
    parser.add_argument("--universe", type=int, default=1000, help="backtest-screen: ユニバースの銘柄数")
    parser.add_argument("--out", help="backtest-screen: 結果の JSON を書くファイル")
    parser.add_argument("--version", default="s1-v1", help="backtest-screen: 段 1 の版 (s1-v1 / s1-v2)")
    parser.add_argument(
        "--fundamentals-only", action="store_true", help="backtest-screen: 決算の数字を取り込んだ銘柄だけで検証する"
    )
    parser.add_argument("--since", type=date.fromisoformat, help="sim: この日からの参考の計算 (保存しない)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    settings = Settings.from_env()
    engine = make_engine(settings.database_url)
    if args.command == "serve":
        serve(settings, engine)
    elif args.command == "ingest":
        print(json.dumps({"ingested": run_ingest(settings, engine)}))
    elif args.command == "score":
        print(json.dumps(run_score(settings, engine)))
    elif args.command == "daily":
        print(json.dumps(run_daily(settings, engine), ensure_ascii=False))
    elif args.command == "weekly":
        print(run_weekly(settings, engine, args.date))
    elif args.command == "news-causes":
        print(json.dumps(run_news_causes(settings, engine), ensure_ascii=False))
    elif args.command == "calibrate-k":
        data = YFinanceData(history_start=date.today() - timedelta(days=365 * HISTORY_YEARS))
        result = calibrate.calibrate_k(data, sorted(scoring.sector_map()))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "summary":
        print(json.dumps(summary(engine), ensure_ascii=False, indent=2))
    elif args.command == "screen":
        print(json.dumps(run_screen(settings, engine), ensure_ascii=False))
    elif args.command == "screen-summary":
        print(json.dumps(screening.summary_by_stage(engine), ensure_ascii=False, indent=2, default=str))
    elif args.command == "backtest-screen":
        result = backtest.run_backtest(
            engine, years=args.years, universe=args.universe, version=args.version,
            fundamentals_only=args.fundamentals_only,
        )
        text = backtest.dumps(result)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(text)
        print(backtest.dumps({k: v for k, v in result.items() if k != "monthly"}))
    elif args.command == "sim":
        result = sim_run.run(engine, SimSettings.from_env(), since=args.since)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    elif args.command == "backfill":
        print(json.dumps(run_backfill(settings, engine), ensure_ascii=False, indent=2))
    elif args.command == "fast-summary":
        print(json.dumps(fast_eval.summary(engine), ensure_ascii=False, indent=2, default=str))
    elif args.command == "funnel-summary":
        print(funnel.dumps(funnel.summary(engine)))


if __name__ == "__main__":
    main()
