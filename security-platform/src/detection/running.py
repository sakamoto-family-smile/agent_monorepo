"""Mac mini で動いているコンテナのイメージの SBOM を作る (ホストで実行: ``make detection-running``)。

対象は ``docker ps`` から決める。services.yaml の ``containers`` は、見つかったコンテナがどのサービスのものかを
決めるだけで、どこにも当てはまらないコンテナも調べる (detection が「未登録」として扱う)。

1. 動いているコンテナごとに、compose の <プロジェクト>/<サービス> とイメージのダイジェストを調べる。
   決まった時間だけ動くもの (services.yaml の ``local_images``) は、イメージのタグから調べる
2. まだ SBOM の無いイメージだけ ``docker save`` で書き出し、通信できない syft コンテナで CycloneDX JSON にする
3. マニフェスト ``_running.json`` を書き換える。調べられなかったものは理由と一緒に ``errors`` に残す

``docker inspect`` からは決めた項目だけを取り出す (env・起動の引数は読まない)。SQLite には触らない。
Docker に聞けなければマニフェストを書き換えずに失敗する (前回の SBOM で照合を続け、古くなれば監視が知らせる)。
"""
from __future__ import annotations

import json
import logging
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..common.services import Service
from ..common.timeutil import parse_iso, to_iso, utc_now
from .images import (
    RUNNING,
    Runner,
    blob_path,
    is_digest,
    manifest_path,
    prune,
    read_manifest,
    run_command,
    save_sbom,
    write_atomic,
)

logger = logging.getLogger(__name__)

LOCAL_PREFIX = "local:"
KEEP_MISSING = timedelta(hours=24)  # 止まったコンテナの SBOM を残す長さ (作り直しの間に Finding を閉じない)
ADHOC_MIN_AGE = timedelta(hours=1)  # compose の外で動かしたコンテナは、これより長く動いていれば調べる
REASON_MAX = 300
_LABEL = "com.docker.compose."
_FORMAT = (
    '{"name":{{json .Name}},"image":{{json .Config.Image}},"digest":{{json .Image}},'
    '"started_at":{{json .State.StartedAt}},'
    f'"project":{{{{json (index .Config.Labels "{_LABEL}project")}}}},'
    f'"service":{{{{json (index .Config.Labels "{_LABEL}service")}}}},'
    f'"oneoff":{{{{json (index .Config.Labels "{_LABEL}oneoff")}}}}}}'
)


@dataclass(frozen=True)
class Target:
    ref: str  # <プロジェクト>/<サービス>・container/<名前>・local:<タグ>
    image: str
    digest: str


@dataclass
class RunningResult:
    images: int = 0
    generated: int = 0
    removed: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)


class RunningSbomCollector:
    def __init__(self, sbom_dir: Path, syft_image: str, runner: Runner = run_command) -> None:
        self.sbom_dir = sbom_dir
        self.syft_image = syft_image
        self.run = runner

    def _inspect(self) -> list[dict[str, Any]]:
        # 一覧を取ってから調べるまでに終わるコンテナがあるので、1 回だけやり直す
        for last in (False, True):
            ids = self.run(["docker", "ps", "--quiet", "--no-trunc"], None).split()
            if not ids:
                return []
            try:
                out = self.run(["docker", "inspect", "--type", "container", "--format", _FORMAT, *ids], None)
            except RuntimeError:
                if last:
                    raise
                continue
            return [json.loads(line) for line in out.splitlines() if line.strip()]
        return []

    def targets(self, now: datetime) -> list[Target]:
        found: dict[tuple[str, str], Target] = {}
        for c in self._inspect():
            if c["oneoff"] == "True":
                continue  # docker compose run (make ... の単発の実行)
            if c["project"] and c["service"]:
                ref = f"{c['project']}/{c['service']}"
            elif now - parse_iso(c["started_at"]) < ADHOC_MIN_AGE:
                continue
            else:
                ref = f"container/{c['name'].removeprefix('/')}"
            if not is_digest(c["digest"]):
                raise RuntimeError(f"{ref}: イメージのダイジェストが不正です")
            found[(ref, c["digest"])] = Target(ref, c["image"], c["digest"])
        return sorted(found.values(), key=lambda t: (t.ref, t.digest))

    def _generate(self, digest: str) -> None:
        self.sbom_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".save-", dir=self.sbom_dir) as tmp:
            Path(tmp).chmod(0o755)  # syft は別のユーザーで動く
            self.run(["docker", "save", "--output", f"{tmp}/image.tar", digest], None)
            (Path(tmp) / "image.tar").chmod(0o644)
            out = self.run([
                "docker", "run", "--rm", "--network", "none", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "-e", "SYFT_CHECK_FOR_APP_UPDATE=false",
                "-v", f"{tmp}:/in:ro", self.syft_image, "docker-archive:/in/image.tar", "-o", "cyclonedx-json", "-q",
            ], None)
        save_sbom(self.sbom_dir, digest, out)

    def collect(self, services: list[Service]) -> RunningResult:
        now = utc_now()
        result = RunningResult()
        targets = self.targets(now)
        for tag in sorted({t for s in services for t in s.local_images}):
            ref = f"{LOCAL_PREFIX}{tag}"
            try:
                digest = self.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], None).strip()
            except RuntimeError as e:
                result.errors.append({"ref": ref, "reason": str(e)[:REASON_MAX]})
                continue
            targets.append(Target(ref, tag, digest))
        entries = []
        failed: dict[str, str] = {}  # 同じイメージを何度も試さない
        for t in targets:
            if t.digest not in failed and not blob_path(self.sbom_dir, t.digest).exists():
                logger.info("%s (%s) の SBOM を作ります", t.ref, t.digest[:19])
                try:
                    self._generate(t.digest)
                    result.generated += 1
                except Exception as e:  # noqa: BLE001  1 つの失敗で他を止めない
                    failed[t.digest] = str(e)[:REASON_MAX]
            if t.digest in failed:
                logger.warning("%s: %s", t.ref, failed[t.digest])
                result.errors.append({"ref": t.ref, "reason": failed[t.digest]})
                continue
            entries.append({"ref": t.ref, "image": t.image, "digest": t.digest,
                            "sbom": blob_path(self.sbom_dir, t.digest).name, "seen_at": to_iso(now)})
        result.images = len(entries)
        entries += self._recently_seen({t.ref for t in targets}, now)
        write_atomic(manifest_path(self.sbom_dir, RUNNING), json.dumps(
            {"generated_at": to_iso(now), "images": entries, "errors": result.errors},
            ensure_ascii=False, indent=2) + "\n")
        result.removed = prune(self.sbom_dir, services)
        return result

    def _recently_seen(self, current: set[str], now: datetime) -> list[dict[str, Any]]:
        """今は動いていないが、少し前まで動いていたもの。"""
        try:
            previous = (read_manifest(self.sbom_dir, RUNNING) or {"images": []})["images"]
            return [e for e in previous
                    if e["ref"] not in current and not e["ref"].startswith(LOCAL_PREFIX)
                    and now - parse_iso(e["seen_at"]) < KEEP_MISSING
                    and blob_path(self.sbom_dir, e["digest"]).exists()]
        except (ValueError, KeyError, TypeError) as e:
            logger.warning("前回のマニフェストを読めません (%s)", e)
            return []


def unregistered(refs: list[str], services: list[Service]) -> list[str]:
    """services.yaml のどのサービスにも当てはまらないもの。"""
    return sorted({r for r in refs if not any(s.owns(r) for s in services)})
