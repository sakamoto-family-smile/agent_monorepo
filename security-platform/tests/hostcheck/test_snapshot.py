"""収集結果のファイルと health。"""
from __future__ import annotations

import stat
from datetime import timedelta

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from src.common.paths import DataPaths
from src.common.timeutil import to_iso, utc_now
from src.hostcheck import __main__ as cli
from src.hostcheck.snapshot import (
    Item,
    Snapshot,
    list_snapshots,
    prune_snapshots,
    read_snapshot,
    write_snapshot,
)

OK = Item(id="macos.version", status="ok", value={"version": "27.3.1"})
UNKNOWN = Item(id="docker.engine", status="unknown", reason="docker が動いていません")


def snap(hours_ago: float, *items: Item) -> Snapshot:
    return Snapshot(host="mac-1", collected_at=to_iso(utc_now() - timedelta(hours=hours_ago)), items=list(items))


def test_item_needs_value_or_reason():
    for bad in ({"status": "ok"}, {"status": "unknown"}, {"status": "ok", "value": {}, "reason": "x"},
                {"status": "unknown", "value": {}, "reason": "x"}, {"status": "ng", "value": {}}):
        with pytest.raises(ValidationError):
            Item(id="x", **bad)


def test_write_read_and_prune(tmp_path):
    old, new = snap(24 * 31, OK), snap(0, OK, UNKNOWN)
    write_snapshot(tmp_path, old)
    path = write_snapshot(tmp_path, new)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert read_snapshot(path) == new
    (tmp_path / "other.json").write_text("{}")
    assert prune_snapshots(tmp_path, timedelta(days=30), utc_now()) == 1
    assert list_snapshots(tmp_path) == [path]
    assert (tmp_path / "other.json").exists()


@pytest.mark.parametrize(("snapshots", "code", "text"), [
    ([], 1, "収集がありません"),
    ([snap(1, OK)], 0, "直近 24 時間: 1 回"),
    ([snap(2, UNKNOWN), snap(1, OK)], 0, "docker.engine: 1 回"),  # 直っていれば回数だけ見せる
    ([snap(1, OK, UNKNOWN)], 1, "今も確認できない: docker.engine"),
    ([snap(5, OK)], 1, "収集が止まっています"),
])
def test_health(tmp_path, monkeypatch, snapshots, code, text):
    paths = DataPaths(tmp_path)
    monkeypatch.setattr(cli, "default_paths", lambda: paths)
    for s in snapshots:
        write_snapshot(paths.host_snapshots_dir, s)
    result = CliRunner().invoke(cli.app, ["health"])
    assert result.exit_code == code, result.output
    assert text in result.output


def test_only_does_not_write(tmp_path, monkeypatch):
    paths = DataPaths(tmp_path)
    monkeypatch.setattr(cli, "default_paths", lambda: paths)
    result = CliRunner().invoke(cli.app, ["collect", "--only", "network", "--netstat-stdin"], input="")
    assert result.exit_code == 0 and "netstat の結果が空です" in result.output
    assert not paths.host_snapshots_dir.exists()
    assert CliRunner().invoke(cli.app, ["collect", "--only", "nothing"]).exit_code == 2
