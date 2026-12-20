"""cutover スクリプト (scripts/cutover/*.sh, PROPOSAL-0013) を DRY_RUN で動かし、手順の順序を確認する。

順序を間違えると、書き込み中の DB をコピーしたり、古いデータの側に LINE を向けたりするので、
「止める → コピー → 切り替える」の並びをテストで固定する。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SECRETS = {
    "LINE_CHANNEL_SECRET": "line-secret-value",
    "LINE_CHANNEL_ACCESS_TOKEN": "line-token-value",
    "CLAUDE_CODE_OAUTH_TOKEN": "oauth-token-value",
    "LLM_GATEWAY_KEY": "gateway-key-value",
}


@pytest.fixture
def env_file(tmp_path) -> Path:
    path = tmp_path / "local.env"
    lines = [f"{k}={v}" for k, v in SECRETS.items()]
    lines.append("PUBLIC_BASE_URL=https://stock-analysis.tail1234.ts.net")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _dry_run(script: str, env_file: Path, tmp_path: Path) -> list[str]:
    env = {
        **os.environ,
        "DRY_RUN": "1",
        "LOCAL_ENV_FILE": str(env_file),
        "STOCK_LOCAL_DATA_DIR": str(tmp_path / "data"),
    }
    out = subprocess.run(
        ["bash", str(ROOT / "scripts" / "cutover" / script)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for value in SECRETS.values():
        assert value not in out, "秘密情報が表示されている"
    return out.splitlines()


def _index(lines: list[str], needle: str) -> int:
    for i, line in enumerate(lines):
        if needle in line:
            return i
    raise AssertionError(f"{needle!r} が出力にありません:\n" + "\n".join(lines))


def test_to_local_order(env_file, tmp_path):
    lines = _dry_run("to_local.sh", env_file, tmp_path)

    gateway_up = _index(lines, "4000/health/liveliness → HTTP 200")
    funnel_check = _index(lines, "ts.net/api/line/webhook → HTTP 405")
    stop_local = _index(lines, "stop backend")
    close_gcp = _index(lines, "remove-iam-policy-binding")
    drain = _index(lines, "が空になるまで")
    pause = _index(lines, "tasks queues pause")
    copy = _index(lines, "ops.db_copy --force")
    edinet = _index(lines, "edinet_sync.sh down")
    start_local = _index(lines, "--profile public up -d backend")
    switch = _index(lines, "ops.line_webhook set https://stock-analysis.tail1234.ts.net/api/line/webhook")
    standby = _index(lines, "terraform apply -var standby=true")

    # 止めた GCP 側の Cloud SQL が古い版のことがあるので、コピー元にも migration を当てる
    assert "--upgrade-src" in lines[copy]
    assert gateway_up < funnel_check < stop_local < close_gcp < drain < pause < copy < edinet < start_local < switch < standby


def test_to_gcp_order(env_file, tmp_path):
    lines = _dry_run("to_gcp.sh", env_file, tmp_path)

    wake_sql = _index(lines, "--activation-policy=ALWAYS")
    backup = _index(lines, "run_backup")
    stop_local = _index(lines, "stop backend")
    build = _index(lines, "builds submit")
    deploy = _index(lines, "run services update stock-analysis-line")
    push = _index(lines, "ops.secrets_sync push")
    unstandby = _index(lines, "terraform apply -var standby=false")
    resume = _index(lines, "tasks queues resume")
    copy = _index(lines, "ops.db_copy --force")
    edinet = _index(lines, "edinet_sync.sh up")
    switch = _index(lines, "ops.line_webhook set https://stock-analysis-line.example.run.app/api/line/webhook")
    down = _index(lines, "--profile public down")

    # 止めているかもしれない Cloud SQL は、ローカルを止める前に起こす
    assert wake_sql < backup < stop_local < build < deploy < push < unstandby < resume < copy < edinet < switch < down
    # worker / webhook / EDINET Job の 3 つを同じイメージにする
    images = [line for line in lines if "--image" in line]
    assert len(images) == 3
    assert len({line.rsplit("--image ", 1)[1] for line in images}) == 1


def test_to_local_requires_public_base_url(tmp_path):
    env_file = tmp_path / "local.env"
    env_file.write_text("LINE_CHANNEL_SECRET=x\nLINE_CHANNEL_ACCESS_TOKEN=x\nCLAUDE_CODE_OAUTH_TOKEN=x\n", encoding="utf-8")

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "cutover" / "to_local.sh")],
        env={**os.environ, "DRY_RUN": "1", "LOCAL_ENV_FILE": str(env_file)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode != 0
    assert "PUBLIC_BASE_URL" in proc.stderr


def _fake_gcloud(tmp_path: Path, *, has_cache: bool) -> tuple[dict[str, str], Path]:
    """呼ばれた引数を log に書く gcloud。`storage ls` は has_cache に応じて成功・失敗する。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gcloud.log"
    ls_exit = 0 if has_cache else 1
    (bin_dir / "gcloud").write_text(
        f"""#!/bin/bash
echo "$*" >> {log}
if [ "$1 $2" = "storage ls" ]; then exit {ls_exit}; fi
""",
        encoding="utf-8",
    )
    (bin_dir / "gcloud").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STOCK_LOCAL_DATA_DIR": str(tmp_path / "data")}
    return env, log


@pytest.mark.parametrize("has_cache", [True, False])
def test_edinet_sync_down_skips_missing_cache(tmp_path, has_cache):
    env, log = _fake_gcloud(tmp_path, has_cache=has_cache)

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "migrate" / "edinet_sync.sh"), "down"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    calls = log.read_text(encoding="utf-8")
    assert ("storage rsync" in calls) is has_cache
    assert "storage cp" in calls  # Edinetcode.csv は cache の有無にかかわらず取る


def test_offsite_backup_copies_to_gcs(tmp_path):
    env, log = _fake_gcloud(tmp_path, has_cache=True)
    backups = tmp_path / "data" / "backups"
    backups.mkdir(parents=True)
    for name in ("stock_analysis-20261220-030000.db", "stock_analysis-20261227-030000.db", "other.txt"):
        (backups / name).write_text("x", encoding="utf-8")
    env["OFFSITE_BACKUP_DIR"] = "gs://example-backup/"

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "local" / "offsite_backup_launchd.sh"), "run"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    cps = [line for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("storage cp")]
    assert len(cps) == 2  # backup ファイルだけ
    assert all("--no-clobber" in line and line.endswith("gs://example-backup/") for line in cps)


def test_offsite_backup_rejects_bad_weekday(tmp_path):
    env = {**os.environ, "OFFSITE_BACKUP_DIR": "gs://example-backup", "OFFSITE_BACKUP_WEEKDAY": "7", "HOME": str(tmp_path)}

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "local" / "offsite_backup_launchd.sh"), "install"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 2
    assert "OFFSITE_BACKUP_WEEKDAY" in proc.stderr
    assert not (tmp_path / "Library").exists()  # plist を書く前に止まる


def test_scripts_brace_vars_before_multibyte_text():
    # make から呼ぶとロケールが C になり、`$dest、` の「、」の先頭バイトまで変数名として読まれて
    # set -u で落ちる。全角文字の直前の変数は ${dest} のように括る
    import re

    bare = re.compile(rb"\$[A-Za-z_][A-Za-z0-9_]*[\x80-\xff]")
    offenders = [
        f"{path.relative_to(ROOT)}:{i}"
        for path in sorted((ROOT / "scripts").rglob("*.sh"))
        for i, line in enumerate(path.read_bytes().splitlines(), start=1)
        if bare.search(line)
    ]
    assert offenders == []


def test_restore_accepts_fresh_wal_backup(tmp_path):
    # services.backup が作る backup は WAL モードで、横に -shm が無い。mode=ro だけでは開けず
    # integrity_check で止まっていた
    import sqlite3

    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    live = sqlite3.connect(tmp_path / "live.db")
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY)")
    live.execute("INSERT INTO reports VALUES (7)")
    live.commit()
    backup = data / "backups" / "stock_analysis-20261220-094649.db"
    with sqlite3.connect(backup) as out:
        live.backup(out)
    live.close()
    (data / "stock_analysis.db").write_text("old", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"  # backend は止まっている扱い
    fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STOCK_LOCAL_DATA_DIR": str(data)}

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "local" / "restore.sh"), "backups/stock_analysis-20261220-094649.db"],
        cwd=data,
        env=env,
        input="y\n",
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    with sqlite3.connect(data / "stock_analysis.db") as restored:
        assert restored.execute("SELECT id FROM reports").fetchall() == [(7,)]
    assert len(list(data.glob("stock_analysis.db.before-restore-*"))) == 1
    assert not list((data / "backups").glob("*-shm"))  # backup の横にファイルを作らない
