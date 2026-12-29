"""待ち受けている TCP ポート。

``lsof`` は管理者権限が無いと自分のプロセスしか見えないので、全プロセスが出る ``netstat`` を使う。
ただし uv の Python から起動すると、macOS が一覧を空にして返す (終了コードは 0)。
Apple の bash で動く scripts/hostcheck.sh が実行し、結果だけを受け取る。
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any

from ..command import Unknown, unreadable
from . import Check, Context

# 例: tcp4  0  0  127.0.0.1.8002  *.*  LISTEN  0  0  131072  131072  AirPlay Receiver:1498  00100 ...
_LISTEN = re.compile(
    r"^tcp\S*\s+\d+\s+\d+\s+(?P<address>\S+)\.(?P<port>\d+)\s+\S+\s+LISTEN\s+(?:\d+\s+){4}(?P<process>\S.*?):\d+\s+\d+\s"
)


def _scope(address: str) -> str:
    if address == "*":
        return "all"
    try:
        return "loopback" if ipaddress.ip_address(address.partition("%")[0]).is_loopback else "interface"
    except ValueError:  # 長い IPv6 は途中で切れて表示される。狭く見積もらない
        return "interface"


def listening(ctx: Context) -> dict[str, Any]:
    if ctx.netstat is None:
        raise Unknown("netstat の結果がありません (scripts/hostcheck.sh から実行してください)")
    if "Local Address" not in ctx.netstat:
        raise Unknown("netstat の結果が空です (macOS が一覧を隠した可能性があります)")
    found: set[tuple[int, str, str, str]] = set()
    for line in ctx.netstat.splitlines():
        if " LISTEN " not in line:
            continue
        m = _LISTEN.match(line)
        if m is None:
            raise unreadable("netstat の待ち受けの行")
        # プロセス名は OS が 16 文字ほどで切る
        found.add((int(m["port"]), _scope(m["address"]), m["address"], m["process"]))
    return {"tcp": [{"port": p, "scope": s, "address": a, "process": n} for p, s, a, n in sorted(found)]}


CHECKS: dict[str, Check] = {"network.listening": listening}
