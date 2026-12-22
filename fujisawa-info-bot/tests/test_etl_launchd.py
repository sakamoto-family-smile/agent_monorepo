"""scripts/local/etl_launchd.sh run の動き (docker / make / curl は偽物を PATH に置く)。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "local" / "etl_launchd.sh"


def _fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.log"
    _fake(bin_dir, "docker", 'exit "${FAKE_DOCKER_RC:-0}"')
    # make は 2 回目以降の引数を見て失敗させられるようにする
    _fake(
        bin_dir,
        "make",
        f'echo "make $*" >> {calls}\n'
        'case "$*" in *"$FAKE_MAKE_FAIL"*) [ -n "$FAKE_MAKE_FAIL" ] && exit 1;; esac\nexit 0',
    )
    _fake(bin_dir, "curl", f'echo "curl ${{@: -1}}" >> {calls}')
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FUJISAWA_LOCAL_DATA_DIR": str(tmp_path / "data"),
        "CALLS": str(calls),
    }


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """config/ops.env を置けるよう、スクリプトを一時ディレクトリの同じ位置に複製する。"""
    proj = tmp_path / "proj"
    (proj / "scripts" / "local").mkdir(parents=True)
    (proj / "config").mkdir()
    shutil.copy(SCRIPT, proj / "scripts" / "local" / "etl_launchd.sh")
    return proj


def _run(project: Path, env: dict[str, str], **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(project / "scripts" / "local" / "etl_launchd.sh"), "run"],
        env={**env, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def _calls(env: dict[str, str]) -> list[str]:
    path = Path(env["CALLS"])
    return path.read_text().splitlines() if path.exists() else []


def test_run_crawls_then_reindexes_and_pings(project: Path, env: dict[str, str]) -> None:
    (project / "config" / "ops.env").write_text("HEALTHCHECK_PING_BASE=https://hc.example/k\n")

    r = _run(project, env)

    assert r.returncode == 0, r.stderr
    assert _calls(env) == [
        "curl https://hc.example/k/fujisawa-weekly_crawl/start?create=1",
        f"make -C {project} local-etl JOB=weekly_crawl",
        f"make -C {project} local-reindex",
        "curl https://hc.example/k/fujisawa-weekly_crawl?create=1",
    ]
    # 終わったらロックを外す
    assert not (Path(env["FUJISAWA_LOCAL_DATA_DIR"]) / "weekly-crawl.lock").exists()


def test_run_skips_while_previous_run_holds_lock(project: Path, env: dict[str, str]) -> None:
    lock = Path(env["FUJISAWA_LOCAL_DATA_DIR"]) / "weekly-crawl.lock"
    lock.mkdir(parents=True)

    r = _run(project, env)

    assert r.returncode == 0
    assert "前の回がまだ動いています" in r.stderr
    assert _calls(env) == []
    # 他の回のロックは消さない
    assert lock.exists()


def test_crawl_failure_pings_fail_and_skips_reindex(project: Path, env: dict[str, str]) -> None:
    (project / "config" / "ops.env").write_text("HEALTHCHECK_PING_BASE=https://hc.example/k\n")

    r = _run(project, env, FAKE_MAKE_FAIL="local-etl")

    assert r.returncode == 1
    calls = _calls(env)
    assert f"make -C {project} local-reindex" not in calls
    assert calls[-1] == "curl https://hc.example/k/fujisawa-weekly_crawl/fail?create=1"
    assert not (Path(env["FUJISAWA_LOCAL_DATA_DIR"]) / "weekly-crawl.lock").exists()


def test_docker_down_fails_without_ping_base(project: Path, env: dict[str, str]) -> None:
    r = _run(project, env, FAKE_DOCKER_RC="1")

    assert r.returncode == 1
    assert "Docker が動いていません" in r.stderr
    # ops.env が無ければ ping しない
    assert _calls(env) == []


def test_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)
