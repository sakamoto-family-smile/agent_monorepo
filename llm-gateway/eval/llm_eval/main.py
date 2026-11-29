"""llm-eval の入口。

    llm-eval serve         # 常駐: 取り込み (毎時) と採点 (毎日 EVAL_SCORE_TIME JST)
    llm-eval ingest        # 1 回だけ取り込む
    llm-eval score         # 1 回だけ採点し、Langfuse に送る
    llm-eval calibrate-k   # 中立の幅の k を固定パネルの過去データから決める (結果を表示するだけ)
    llm-eval summary       # 採点済みの件数と的中率 (Wilson の 95% 信頼区間つき)
"""

from __future__ import annotations

import argparse
import json
import logging
import time as time_mod
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.engine import Engine

from llm_eval import calibrate, ingest, langfuse, metrics, scoring
from llm_eval.config import Settings
from llm_eval.db import make_engine, outcomes, report_snapshots
from llm_eval.prices import YFinanceData

log = logging.getLogger("llm_eval")

LAST_SCORE_KEY = "score:last_run_date"
HISTORY_YEARS = 4


def run_ingest(settings: Settings, engine: Engine) -> int:
    if not settings.agent_api_token:
        log.warning("AGENT_API_TOKEN is not set; skip ingest")
        return 0
    with ingest.agent_client(settings.agent_api_url, settings.agent_api_token) as client:
        n = ingest.ingest(engine, client)
    ingest.set_state(engine, "ingest:last_success", datetime.now(UTC).isoformat())
    return n


def run_score(settings: Settings, engine: Engine) -> dict:
    if not settings.scoring_enabled:
        log.info("EVAL_SCORING_ENABLED=false; skip scoring")
        return {}
    data = YFinanceData(history_start=date.today() - timedelta(days=365 * HISTORY_YEARS), engine=engine)
    counts = scoring.score_due(engine, data, settings.neutral_k)
    if settings.langfuse_enabled and settings.langfuse_public_key:
        with langfuse.langfuse_client(
            settings.langfuse_host, settings.langfuse_public_key, settings.langfuse_secret_key
        ) as client:
            counts["langfuse_sent"] = langfuse.post_pending(engine, client)
    ingest.set_state(engine, "score:last_success", datetime.now(UTC).isoformat())
    return counts


def summary(engine: Engine) -> dict:
    with engine.connect() as conn:
        rows = [
            dict(r._mapping)
            for r in conn.execute(
                select(report_snapshots.c.run_kind, outcomes).join(
                    outcomes, outcomes.c.report_id == report_snapshots.c.report_id
                )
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
    """取り込みを毎時、採点を毎日決まった時刻 (JST) に流す。"""
    hh, mm = (int(x) for x in settings.score_time.split(":"))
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
            ingest.set_state(engine, LAST_SCORE_KEY, today)
        time_mod.sleep(60)


def _safely(name: str, fn, *args) -> None:
    try:
        log.info("%s: %s", name, fn(*args))
    except Exception:
        log.exception("%s failed", name)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="llm-eval")
    parser.add_argument("command", choices=["serve", "ingest", "score", "calibrate-k", "summary"])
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
    elif args.command == "calibrate-k":
        data = YFinanceData(history_start=date.today() - timedelta(days=365 * HISTORY_YEARS))
        result = calibrate.calibrate_k(data, sorted(scoring.sector_map()))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "summary":
        print(json.dumps(summary(engine), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
