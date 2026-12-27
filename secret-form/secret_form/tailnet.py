"""tailscale serve で、tailnet の中にだけ HTTPS で出す。"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404
from dataclasses import dataclass

APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
HTTPS_PORT = 8443


class TailnetError(RuntimeError):
    pass


@dataclass(frozen=True)
class Node:
    host: str
    owner: str


def _cli() -> str:
    return shutil.which("tailscale") or APP_CLI


def parse_status(raw: str) -> Node:
    status = json.loads(raw)
    if status.get("BackendState") != "Running":
        raise TailnetError("Tailscale がつながっていません")
    me = status["Self"]
    owner = status.get("User", {}).get(str(me["UserID"]), {}).get("LoginName", "")
    host = me["DNSName"].rstrip(".")
    if not owner or not host:
        raise TailnetError("Tailscale の持ち主か端末名がわかりません")
    return Node(host=host, owner=owner)


def current_node() -> Node:
    res = subprocess.run(  # nosec B603
        [_cli(), "status", "--json"], capture_output=True, text=True, timeout=15, check=False
    )
    if res.returncode:
        raise TailnetError("Tailscale の状態を読めませんでした")
    return parse_status(res.stdout)


def start_serve(port: int) -> subprocess.Popen:
    """前面で動かす。プロセスを止めると公開も消えるので、設定が残らない。"""
    return subprocess.Popen(  # nosec B603
        [_cli(), "serve", f"--https={HTTPS_PORT}", f"http://127.0.0.1:{port}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
