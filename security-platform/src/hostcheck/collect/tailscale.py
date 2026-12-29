"""Tailscale の公開口 (Serve は tailnet の中だけ、Funnel はインターネット)。

サイドカーは、実際の設定が origin/main の設定ファイルと同じかも調べる。手元の作業コピーと比べると、
設定ファイルごと書き換えられたときに気づけない。
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from ..command import Unknown, output, unreadable
from ..snapshot import Item
from . import Check, Context
from .docker import container_name, inspect_running, mount_source

APP = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
SIDECAR_IMAGE = re.compile(r"^(?:docker\.io/|ghcr\.io/)?tailscale/tailscale(?:[:@]|$)")
SERVE_CONFIG = "/config/serve.json"
_KNOWN_KEYS = {"TCP", "Web", "AllowFunnel", "Foreground", "Services", "ETag", "Version"}


def published(config: Any, service: str | None = None) -> list[dict[str, Any]]:
    """``serve status --json`` を「どのポートのどのパスを、どこに渡し、インターネットに出すか」に直す。

    知らないキーは、公開口を見落とさないように unknown にする。
    """
    if not isinstance(config, dict) or not set(config) <= _KNOWN_KEYS:
        raise unreadable("tailscale serve status")
    funnel = {_port(host) for host, allowed in (config.get("AllowFunnel") or {}).items() if allowed}
    out: list[dict[str, Any]] = []

    def add(port: int, path: str | None, target: str) -> None:
        out.append({"port": port, "path": path, "target": target, "funnel": port in funnel, "service": service})

    for port, tcp in (config.get("TCP") or {}).items():
        if forward := tcp.get("TCPForward"):
            add(int(port), None, forward)
    for host, web in (config.get("Web") or {}).items():
        for path, handler in (web.get("Handlers") or {}).items():
            # Text は中身そのものなので残さない
            target = handler.get("Proxy") or handler.get("Path") or handler.get("Redirect") or "(text)"
            add(_port(host), path, target)
    # `tailscale funnel 3000` のように、端末を開いているあいだだけの公開
    for session in (config.get("Foreground") or {}).values():
        out += published(session, service)
    for name, svc in (config.get("Services") or {}).items():
        out += published(svc, name)
    return sorted(out, key=lambda p: (p["service"] or "", p["port"], p["path"] or ""))


def _port(host: str) -> int:
    return int(host.rpartition(":")[2])


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as e:
        raise unreadable("tailscale serve status") from e


def host(ctx: Context) -> dict[str, Any]:
    if not APP.exists():
        return {"installed": False, "published": []}
    return {"installed": True, "published": published(_json(output(ctx.run, [str(APP), "serve", "status", "--json"])))}


def _item(check_id: str, subject: str, read: Callable[[], dict[str, Any]]) -> Item:
    """1 つのサイドカーで失敗しても、ほかのサイドカーは調べる。"""
    try:
        return Item(id=check_id, subject=subject, status="ok", value=read())
    except Unknown as e:
        return Item(id=check_id, subject=subject, status="unknown", reason=str(e))


def _sidecars(ctx: Context) -> list[dict[str, Any]]:
    found = [c for c in inspect_running(ctx) if SIDECAR_IMAGE.match(c["Config"]["Image"])]
    return sorted(found, key=container_name)


def _actual(ctx: Context, container: dict[str, Any]) -> list[dict[str, Any]]:
    argv = ["docker", "exec", container["Id"], "tailscale", "serve", "status", "--json"]
    return published(_json(output(ctx.run, argv)))


def sidecars(ctx: Context) -> Iterable[Item]:
    for c in _sidecars(ctx):
        def read(c: dict[str, Any] = c) -> dict[str, Any]:
            version = output(ctx.run, ["docker", "exec", c["Id"], "tailscale", "version"]).split()
            if not version:
                raise unreadable("tailscale version")
            return {"version": version[0], "published": _actual(ctx, c)}

        yield _item("tailscale.sidecar", container_name(c), read)


def _declared(ctx: Context, container: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    source = next((m["Source"] for m in container["Mounts"] if m["Destination"] == SERVE_CONFIG), None)
    if source is None:
        raise Unknown(f"{SERVE_CONFIG} がマウントされていません")
    path = mount_source(source)
    repo = next((p for p in path.parents if (p / ".git").exists()), None)
    if repo is None:
        raise Unknown("公開口の設定ファイルが git の外にあります")
    relative = path.relative_to(repo)
    try:
        config = json.loads((ctx.main_mirror / relative).read_text(encoding="utf-8"))
    except OSError as e:
        raise Unknown(f"main の写しに {relative} がありません") from e
    except ValueError as e:
        raise unreadable(str(relative)) from e
    return str(relative), published(config)


def sidecar_drift(ctx: Context) -> Iterable[Item]:
    for c in _sidecars(ctx):
        def read(c: dict[str, Any] = c) -> dict[str, Any]:
            file, declared = _declared(ctx, c)
            actual = _actual(ctx, c)
            return {
                "file": file, "matches": actual == declared,
                "extra": [p for p in actual if p not in declared],
                "missing": [p for p in declared if p not in actual],
            }

        yield _item("tailscale.sidecar_config", container_name(c), read)


CHECKS: dict[str, Check] = {
    "tailscale.host": host,
    "tailscale.sidecar": sidecars,
    "tailscale.sidecar_config": sidecar_drift,
}
