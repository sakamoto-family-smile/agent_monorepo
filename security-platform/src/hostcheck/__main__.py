"""Mac の状態の収集 (ホストで実行する)。

    scripts/hostcheck.sh [--only macos]   # 1 回集める (= collect。launchd で 1 時間ごと)。--only は表示だけで保存しない
    python -m src.hostcheck health        # 直近 24 時間の収集を確かめる (止まっている・unknown があれば exit 1)
"""
from __future__ import annotations

import logging
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

import typer
from pydantic import ValidationError

from ..common.paths import default_paths
from ..common.timeutil import utc_now
from ..config import settings
from ..detection.host_inventory import default_host_id
from .collect import Context, collect
from .snapshot import (
    Item,
    list_snapshots,
    prune_snapshots,
    read_snapshot,
    snapshot_time,
    write_snapshot,
)

app = typer.Typer(add_completion=False, no_args_is_help=True)
HEALTH_WINDOW = timedelta(hours=24)


def _name(item: Item) -> str:
    return f"{item.id} [{item.subject}]" if item.subject else item.id


@app.command("collect")
def collect_command(
    only: str = typer.Option("", help="調べる項目 (前方一致)。結果は表示だけで保存しない"),
    netstat_stdin: bool = typer.Option(False, help="標準入力から netstat -anv -p tcp の出力を読む"),
) -> None:
    paths = default_paths()
    ctx = Context(Path.home(), paths.main_mirror_dir, sys.stdin.read() if netstat_stdin else None)
    snapshot = collect(settings.host_id or default_host_id(), ctx, only or None)
    if only:
        if not snapshot.items:
            typer.echo(f"{only} に当たる項目がありません", err=True)
            raise typer.Exit(2)
        typer.echo(snapshot.model_dump_json(indent=1))
        return
    path = write_snapshot(paths.host_snapshots_dir, snapshot)
    prune_snapshots(paths.host_snapshots_dir, timedelta(days=settings.host_snapshot_retention_days), utc_now())
    unknown = snapshot.unknown
    typer.echo(f"{snapshot.collected_at} {len(snapshot.items)} 件を調べました (確認できない {len(unknown)} 件): {path}")
    for item in unknown:
        typer.echo(f"  ? {_name(item)}: {item.reason}")


@app.command()
def health() -> None:
    now = utc_now()
    files = [p for p in list_snapshots(default_paths().host_snapshots_dir) if now - snapshot_time(p) <= HEALTH_WINDOW]
    if not files:
        typer.echo("直近 24 時間の収集がありません")
        raise typer.Exit(1)
    unknown: Counter[str] = Counter()
    broken = 0
    latest: list[Item] = []
    for path in files:
        try:
            snapshot = read_snapshot(path)
        except (OSError, ValidationError):
            broken += 1
            continue
        latest = snapshot.unknown
        unknown.update(_name(i) for i in latest)
    age = now - snapshot_time(files[-1])
    stale = age > timedelta(hours=settings.hostcheck_max_age_hours)
    typer.echo(f"直近 24 時間: {len(files)} 回 (読めないファイル {broken})、最後は {int(age.total_seconds() // 60)} 分前"
               + (" — 収集が止まっています" if stale else ""))
    for name, count in unknown.most_common():
        typer.echo(f"  ? {name}: {count} 回")
    for item in latest:
        typer.echo(f"  今も確認できない: {_name(item)}: {item.reason}")
    if stale or broken or latest:
        raise typer.Exit(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app()
