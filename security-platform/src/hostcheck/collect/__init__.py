"""調べる項目の一覧と、1 回分の収集。"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...common.timeutil import utc_now_iso
from ..command import Runner, Unknown, run_command
from ..snapshot import Item, Snapshot

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Context:
    home: Path
    main_mirror: Path  # origin/main の写し (公開口の設定ファイルの正)
    netstat: str | None = None  # scripts/hostcheck.sh が渡す netstat の出力 (network.py を参照)
    run: Runner = run_command


# 1 つの値を返すか、対象ごとの Item を並べる
Check = Callable[[Context], dict[str, Any] | Iterable[Item]]


def _checks() -> dict[str, Check]:
    from . import docker, macos, network, persistence, tailscale

    return {**macos.CHECKS, **persistence.CHECKS, **network.CHECKS, **docker.CHECKS, **tailscale.CHECKS}


def run_check(check_id: str, check: Check, ctx: Context) -> list[Item]:
    """1 項目を調べる。どんな失敗でも、理由つきの unknown を必ず 1 つ残す。"""
    try:
        result = check(ctx)
        if isinstance(result, dict):
            return [Item(id=check_id, status="ok", value=result)]
        return list(result)
    except Unknown as e:
        return [Item(id=check_id, status="unknown", reason=str(e))]
    except Exception as e:
        # 例外の文にはコマンドの出力が混ざりうるので、種類だけを残す
        logger.exception("%s を調べられません", check_id)
        return [Item(id=check_id, status="unknown", reason=f"収集の処理で例外が出ました ({type(e).__name__})")]


def collect(host: str, ctx: Context, only: str | None = None) -> Snapshot:
    """``only`` は項目の前方一致 (例: ``macos``、``docker.container``)。"""
    items = [
        item
        for check_id, check in _checks().items()
        if only is None or check_id.startswith(only)
        for item in run_check(check_id, check, ctx)
    ]
    return Snapshot(host=host, collected_at=utc_now_iso(), items=items)
