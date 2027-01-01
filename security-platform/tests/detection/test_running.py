"""動いているコンテナの SBOM (make detection-running) のテスト。docker は偽物に差し替える。"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from src.common.services import Service
from src.common.timeutil import to_iso, utc_now
from src.detection.images import RUNNING, blob_path, manifest_path, read_manifest
from src.detection.running import RunningSbomCollector, unregistered

D1, D2, D3 = ("sha256:" + c * 64 for c in "123")
CDX = json.dumps({"bomFormat": "CycloneDX", "components": []})


def container(name: str, digest: str, project: str | None = None, service: str | None = None, *,
              oneoff: str = "", age: timedelta = timedelta(days=1)) -> dict[str, Any]:
    return {"name": f"/{name}", "image": f"{name}:local", "digest": digest, "project": project or "",
            "service": service or "", "oneoff": oneoff, "started_at": to_iso(utc_now() - age)}


class FakeDocker:
    def __init__(self, *containers: dict[str, Any]) -> None:
        self.containers = list(containers)
        self.tags: dict[str, str] = {}
        self.gone: set[str] = set()  # 手元に残っていないイメージ
        self.inspect_failures = 0
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], env: Mapping[str, str] | None) -> str:
        self.calls.append(argv)
        assert argv[0] == "docker" and env is None
        match argv[1]:
            case "ps":
                return "".join(f"id{i}\n" for i in range(len(self.containers)))
            case "inspect":
                if self.inspect_failures:
                    self.inspect_failures -= 1
                    raise RuntimeError("docker inspect が失敗しました: No such container")
                return "".join(json.dumps(c) + "\n" for c in self.containers)
            case "image":
                if argv[-1] not in self.tags:
                    raise RuntimeError("docker image が失敗しました: No such image")
                return self.tags[argv[-1]] + "\n"
            case "save":
                if argv[-1] in self.gone:
                    raise RuntimeError("docker save が失敗しました: No such image")
                Path(argv[3]).write_text("tar")
                return ""
            case "run":
                return CDX
        raise AssertionError(argv)

    def count(self, command: str) -> int:
        return sum(c[1] == command for c in self.calls)


def svc(id_: str, *containers: str, **kw: Any) -> Service:
    return Service(id=id_, path=f"{id_}/", exposure="external", deployed=True, containers=containers, **kw)


def refs(sbom_dir: Path) -> list[tuple[str, str]]:
    manifest = read_manifest(sbom_dir, RUNNING)
    assert manifest is not None
    return [(e["ref"], e["digest"]) for e in manifest["images"]]


def test_collects_every_running_image_once(tmp_path):
    docker = FakeDocker(
        container("app-web-1", D1, "app", "web"), container("app-job-1", D1, "app", "job"),
        container("db", D2), container("just-started", D3, age=timedelta(minutes=5)),
        container("app-run-x", D3, "app", "web", oneoff="True"),
    )
    c = RunningSbomCollector(tmp_path, "syft@sha256:x", docker)
    r = c.collect([svc("app", "app/*")])
    assert (r.images, r.generated, r.errors) == (3, 2, [])
    assert refs(tmp_path) == [("app/job", D1), ("app/web", D1), ("container/db", D2)]
    syft = next(a for a in docker.calls if a[1] == "run")
    assert syft[syft.index("--network") + 1] == "none"
    assert not list(tmp_path.glob(".save-*"))  # 書き出したイメージは残さない

    assert c.collect([svc("app", "app/*")]).generated == 0  # 同じイメージは作り直さない
    assert docker.count("save") == 2


def test_inspect_reads_only_chosen_fields(tmp_path):
    docker = FakeDocker(container("a", D1, "app", "web"))
    RunningSbomCollector(tmp_path, "syft", docker).collect([])
    argv = next(a for a in docker.calls if a[1] == "inspect")
    assert "--format" in argv
    assert not any(word in argv[argv.index("--format") + 1] for word in ("Env", "Cmd", "Args", "Mounts"))


def test_failures_are_recorded_and_others_continue(tmp_path):
    docker = FakeDocker(container("a", D1, "app", "old"), container("b", D2, "app", "web"))
    docker.gone.add(D1)
    r = RunningSbomCollector(tmp_path, "syft", docker).collect([svc("app", "app/*", local_images=("etl:local",))])
    assert sorted(e["ref"] for e in r.errors) == ["app/old", "local:etl:local"]
    assert refs(tmp_path) == [("app/web", D2)]
    manifest = read_manifest(tmp_path, RUNNING)
    assert manifest is not None and manifest["errors"] == r.errors


def test_docker_failure_keeps_previous_manifest(tmp_path):
    docker = FakeDocker(container("a", D1, "app", "web"))
    c = RunningSbomCollector(tmp_path, "syft", docker)
    docker.inspect_failures = 1  # 調べるあいだに終わったコンテナ。1 回はやり直す
    c.collect([])
    before = manifest_path(tmp_path, RUNNING).read_text()
    docker.inspect_failures = 2
    with pytest.raises(RuntimeError):
        c.collect([])
    assert manifest_path(tmp_path, RUNNING).read_text() == before


def test_stopped_container_is_kept_for_a_day(tmp_path):
    docker = FakeDocker(container("a", D1, "app", "web"), container("b", D2, "app", "db"))
    c = RunningSbomCollector(tmp_path, "syft", docker)
    c.collect([])
    docker.containers.pop()
    assert c.collect([]).images == 1
    assert refs(tmp_path) == [("app/web", D1), ("app/db", D2)]

    path = manifest_path(tmp_path, RUNNING)
    data = json.loads(path.read_text())
    data["images"][1]["seen_at"] = to_iso(utc_now() - timedelta(hours=25))
    path.write_text(json.dumps(data))
    assert c.collect([]).removed == 1
    assert refs(tmp_path) == [("app/web", D1)]
    assert not blob_path(tmp_path, D2).exists()

    docker.containers[0]["digest"] = D3  # イメージを入れ替えたら、前のものは残さない
    c.collect([])
    assert refs(tmp_path) == [("app/web", D3)]


def test_local_images_and_old_manifests(tmp_path):
    docker = FakeDocker()
    docker.tags["etl:local"] = D1
    (tmp_path / "stopped.json").write_text(json.dumps({"service_id": "stopped", "images": []}))
    etl = svc("etl", local_images=("etl:local",))
    RunningSbomCollector(tmp_path, "syft", docker).collect([etl, svc("stopped")])
    assert refs(tmp_path) == [("local:etl:local", D1)]
    assert not manifest_path(tmp_path, "stopped").exists()  # images をやめたサービスのマニフェスト


def test_ownership():
    services = [svc("app", "app/*"), svc("one", "shared/one"), svc("etl", local_images=("etl:local",))]
    assert unregistered(
        ["app/web", "shared/one", "shared/two", "application/web", "local:etl:local", "container/x"], services,
    ) == ["application/web", "container/x", "shared/two"]
    for bad in ("*", "*/web", "app", "app/web*", "App/web"):
        with pytest.raises(ValueError):
            svc("bad", bad)
