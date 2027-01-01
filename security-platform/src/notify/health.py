"""取得停止などの監視項目 (FR-I07)。

- intel:<source>: 情報源ごとの最終成功が取得間隔の STALE_FACTOR 倍より古い
- feed:<feed_id>: L4 のフィードの最終成功が FEED_STALE より古い (一度も取れていなければ FEED_FIRST_FAILURES 回失敗で)
- llm:extractor: L4 の記事の抽出待ちが EXTRACT_QUEUE_MAX_AGE より古い (extractor が止まっている・トークン切れ)
- news:brief: 抽出は終わっているのに BRIEF_WINDOW の間 brief が 1 件も付いていない
  (指示や出力の形の崩れで、要約だけ全部捨てている。PROPOSAL-0015)
- detection:scan: 照合の最終成功が照合間隔の STALE_FACTOR 倍より古い
- sbom:<service>: Cloud Run のイメージの SBOM (make detection-images) が IMAGE_SBOM_MAX_AGE_DAYS より古い
- containers:sbom: 動いているコンテナの SBOM の収集 (1 時間ごと) が止まっている
- containers:unscanned: イメージを調べられなかったコンテナがある
- containers:unregistered: services.yaml に無いコンテナが動いている
- host:<host_id>: 開発 PC のツール一覧 (launchd の make detection-host) が HOST_INVENTORY_MAX_AGE_HOURS より古い
- analytics:build: 分析 DB (security.duckdb) の最終成功が更新間隔の STALE_FACTOR 倍より古い
- remediation:mirror: origin/main の写し (detection が照合する) の最終更新が更新間隔の STALE_FACTOR 倍より古い

どれも各サービスの DB・ファイルを読み取り専用で見るだけ。状態が変わったときの通知は pipeline が行う。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from ..common.services import Service
from ..common.timeutil import parse_iso, to_iso
from ..detection.host_inventory import (
    InvalidInventory,
    list_inventories,
    read_inventory,
)
from ..detection.images import RUNNING, read_manifest
from ..detection.running import unregistered
from ..intel.schedule import FEED_STALE, STALE_FACTOR


@dataclass(frozen=True)
class Check:
    key: str
    ok: bool
    detail: str


def _age(now: datetime, last: datetime | None) -> str:
    if last is None:
        return "成功の記録なし"
    hours = (now - last).total_seconds() / 3600
    return f"最終成功 {hours:.0f} 時間前" if hours < 48 else f"最終成功 {hours / 24:.0f} 日前"


def _last(engine: Engine, sql: str, params: dict[str, str]) -> datetime | None:
    with engine.connect() as conn:
        v = conn.execute(text(sql), params).scalar()
    return parse_iso(v) if v else None


def intel_checks(engine: Engine | None, schedule: dict[str, timedelta], now: datetime) -> list[Check]:
    if engine is None:
        return [Check("intel", False, "intel.db がありません")]
    out = []
    for source, interval in schedule.items():
        try:
            last = _last(engine, "SELECT MAX(finished_at) FROM source_runs WHERE source = :s AND status = 'success'",
                         {"s": source})
        except OperationalError as e:
            return [Check("intel", False, f"intel.db を読めません ({e.orig})")]
        ok = last is not None and now - last < interval * STALE_FACTOR
        out.append(Check(f"intel:{source}", ok, _age(now, last)))
    return out


FEED_FIRST_FAILURES = 3


def feed_checks(engine: Engine | None, now: datetime, max_age: timedelta = FEED_STALE) -> list[Check]:
    """config/feeds.yaml にあるフィードごと。intel.db が読めないときは intel_checks が知らせるので何も返さない。"""
    if engine is None:
        return []
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT feed_id, last_success_at, last_error, consecutive_failures FROM feeds "
                "WHERE enabled = 1 ORDER BY feed_id"
            )).all()
    except OperationalError:
        return []
    out = []
    for feed_id, last_success, last_error, failures in rows:
        last = parse_iso(last_success) if last_success else None
        ok = now - last <= max_age if last else failures < FEED_FIRST_FAILURES
        detail = _age(now, last) + (f" / 直近の失敗: {last_error[:200]}" if failures and last_error else "")
        out.append(Check(f"feed:{feed_id}", ok, detail))
    return out


EXTRACT_QUEUE_MAX_AGE = timedelta(hours=48)  # extractor は夜に 1 回動く。1 晩の取りこぼしは許す


def extractor_checks(engine: Engine | None, state_dir: Path | None, now: datetime,
                     max_age: timedelta = EXTRACT_QUEUE_MAX_AGE) -> list[Check]:
    """抽出待ちの最も古い記事の待ち時間。extractor が止まった理由 (data/llm/state/usage.json) も添える。"""
    if engine is None:
        return []
    try:
        with engine.connect() as conn:
            n, oldest = conn.execute(text(
                "SELECT COUNT(*), MIN(queued_at) FROM report_extractions WHERE status = 'queued'"
            )).one()
    except OperationalError:
        return []
    stopped = ""
    if state_dir is not None:
        try:
            state = json.loads((state_dir / "usage.json").read_text())
            if isinstance(state, dict) and state.get("last_stopped"):
                stopped = f" / 直近の停止: {str(state['last_stopped'])[:200]}"
        except (OSError, ValueError):
            pass
    if not n:
        return [Check("llm:extractor", True, "抽出待ちなし" + stopped)]
    waited = now - parse_iso(oldest)
    hours = waited.total_seconds() / 3600
    return [Check("llm:extractor", waited <= max_age,
                  f"抽出待ち {n} 件 (最も古いもので {hours:.0f} 時間前から){stopped}")]


BRIEF_WINDOW = timedelta(hours=48)
BRIEF_MIN_DONE = 3  # これより少ない日は判断しない (記事が少ない日がある)
BRIEF_SINCE_PROMPT = "2026-11-22.1"  # brief を出すようになった指示の版 (src/llm/schema.py の PROMPT_VERSION)


def brief_checks(engine: Engine | None, now: datetime, window: timedelta = BRIEF_WINDOW) -> list[Check]:
    if engine is None:
        return []
    try:
        with engine.connect() as conn:
            done, briefed = conn.execute(text(
                "SELECT COUNT(*), COUNT(severity) FROM report_extractions "
                "WHERE status = 'done' AND finished_at >= :s AND prompt_version >= :v"
            ), {"s": to_iso(now - window), "v": BRIEF_SINCE_PROMPT}).one()
    except OperationalError:
        return []  # intel.db が PROPOSAL-0015 より前
    hours = int(window.total_seconds() // 3600)
    if done < BRIEF_MIN_DONE:
        return [Check("news:brief", True, f"直近 {hours} 時間の抽出 {done} 件 (少ないので判断しない)")]
    return [Check("news:brief", briefed > 0, f"直近 {hours} 時間の抽出 {done} 件のうち要約あり {briefed} 件")]


def detection_checks(
    engine: Engine | None, scan_interval: timedelta, sbom_dir: Path, sbom_max_age: timedelta, now: datetime,
) -> list[Check]:
    if engine is None:
        return [Check("detection", False, "detection.db がありません")]
    try:
        last = _last(engine, "SELECT MAX(finished_at) FROM scan_runs WHERE job = :j AND status = 'success'",
                     {"j": "scan"})
        with engine.connect() as conn:
            services = conn.execute(text("SELECT service_id, config_json FROM services ORDER BY service_id")).all()
    except OperationalError as e:
        return [Check("detection", False, f"detection.db を読めません ({e.orig})")]
    out = [Check("detection:scan", last is not None and now - last < scan_interval * STALE_FACTOR, _age(now, last))]
    for service_id, config in services:
        if not json.loads(config).get("images"):
            continue
        try:
            manifest = read_manifest(sbom_dir, service_id)
        except ValueError as e:
            out.append(Check(f"sbom:{service_id}", False, str(e)))
            continue
        generated = parse_iso(manifest["generated_at"]) if manifest and manifest.get("generated_at") else None
        ok = generated is not None and now - generated <= sbom_max_age
        detail = "SBOM がありません" if generated is None else f"SBOM 作成 {(now - generated).days} 日前"
        out.append(Check(f"sbom:{service_id}", ok, f"{detail} (make detection-images)"))
    return out


def container_checks(engine: Engine | None, sbom_dir: Path, max_age: timedelta, now: datetime) -> list[Check]:
    """動いているコンテナの SBOM (running.py が 1 時間ごとに作る)。照合から漏れているもの自体を知らせる。"""
    key = "containers:sbom"
    try:
        with engine.connect() as conn:  # type: ignore[union-attr]
            configs = conn.execute(text("SELECT config_json FROM services WHERE service_id NOT LIKE 'container-%'"))
            services = [Service.model_validate_json(c) for c in configs.scalars()]
    except (AttributeError, OperationalError, ValueError):
        return []  # detection.db が無い・古い (detection のチェックが知らせる)
    if not any(s.containers for s in services):
        return []
    try:
        manifest = read_manifest(sbom_dir, RUNNING)
        if manifest is None:
            return [Check(key, False, "SBOM がありません (make detection-running)")]
        generated = parse_iso(str(manifest["generated_at"]))
        refs = [str(e["ref"]) for e in manifest["images"]]
        errors = [str(e["ref"]) for e in manifest.get("errors") or []]
    except (ValueError, KeyError, TypeError) as e:
        return [Check(key, False, f"マニフェストを読めません ({e})")]
    hours = (now - generated).total_seconds() / 3600
    unknown = unregistered(refs + errors, services)
    return [
        Check(key, now - generated <= max_age, f"SBOM の収集 {hours:.0f} 時間前 (launchd の hostcheck)"),
        Check("containers:unscanned", not errors,
              f"調べられないイメージ: {', '.join(errors)}" if errors else f"{len(refs)} 件を照合"),
        Check("containers:unregistered", not unknown,
              f"services.yaml に無い: {', '.join(unknown)}" if unknown else "すべて登録済み"),
    ]


def host_checks(hosts_dir: Path, max_age: timedelta, now: datetime) -> list[Check]:
    """開発 PC ごとのツール一覧の新しさ。一覧ファイルを消したホストは監視しない。"""
    out = []
    for path in list_inventories(hosts_dir):
        key = f"host:{path.stem}"
        try:
            generated = parse_iso(str(read_inventory(path)["generated_at"]))
        except (InvalidInventory, KeyError, ValueError) as e:
            out.append(Check(key, False, str(e)))
            continue
        hours = (now - generated).total_seconds() / 3600
        out.append(Check(key, now - generated <= max_age,
                         f"ツール一覧の作成 {hours:.0f} 時間前 (launchd の make detection-host)"))
    return out


def analytics_checks(last: datetime | None, interval: timedelta, now: datetime) -> list[Check]:
    """分析 DB の新しさ。失敗しても古い DB が残って使え続けるので、止まったことに気づきにくい。"""
    ok = last is not None and now - last < interval * STALE_FACTOR
    return [Check("analytics:build", ok, f"分析 DB の更新: {_age(now, last)}")]


def remediation_checks(engine: Engine | None, mirror_interval: timedelta, now: datetime) -> list[Check]:
    """origin/main の写しの新しさ。止まると detection は古い main を照合し続ける (自動改修の結果も反映されない)。"""
    key = "remediation:mirror"
    if engine is None:
        return [Check(key, False, "remediation.db がありません (remediation サービス)")]
    try:
        last = _last(engine, "SELECT MAX(finished_at) FROM job_runs WHERE job = :j AND status = 'success'",
                     {"j": "mirror"})
    except OperationalError as e:
        return [Check(key, False, f"remediation.db を読めません ({e.orig})")]
    ok = last is not None and now - last < mirror_interval * STALE_FACTOR
    return [Check(key, ok, f"main の写し (照合の対象): {_age(now, last)}")]
