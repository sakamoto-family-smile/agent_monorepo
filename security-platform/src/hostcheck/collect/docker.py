"""動いているコンテナの動かし方。

``docker inspect`` の出力から決めた項目だけを写す。env・起動の引数・決めたもの以外のラベルには
認証情報が入りうるので残さない。
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..command import Output, Unknown, output, unreadable
from ..snapshot import Item
from . import Check, Context

HOST_MOUNT_PREFIX = "/host_mnt"  # Docker Desktop が付ける、Mac 側のパスの接頭辞


def inspect_running(ctx: Context) -> list[dict[str, Any]]:
    # 一覧を取ってから調べるまでに終わるコンテナ (make ... run など) があるので、1 回だけやり直す
    done = Output(1, "")
    for _ in range(2):
        ids = output(ctx.run, ["docker", "ps", "--quiet", "--no-trunc"]).split()
        if not ids:
            return []
        done = ctx.run(["docker", "inspect", "--type", "container", *ids])
        if done.code == 0:
            break
    else:
        raise Unknown(f"docker inspect が失敗しました (終了コード {done.code})")
    try:
        data = json.loads(done.out)
    except ValueError as e:
        raise unreadable("docker inspect") from e
    if not isinstance(data, list):
        raise unreadable("docker inspect")
    return data


def container_name(c: dict[str, Any]) -> str:
    return c["Name"].removeprefix("/")


def mount_source(source: str) -> Path:
    return Path(source.removeprefix(HOST_MOUNT_PREFIX) if source.startswith(f"{HOST_MOUNT_PREFIX}/") else source)


def _shown(source: str, home: Path) -> str:
    path = mount_source(source)
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def describe(c: dict[str, Any], home: Path) -> dict[str, Any]:
    config, host, state = c["Config"], c["HostConfig"], c["State"]
    labels = config.get("Labels") or {}
    user = config.get("User") or ""
    healthcheck = (config.get("Healthcheck") or {}).get("Test") or []
    mounts = [
        {"type": m["Type"], "source": m.get("Name") if m["Type"] == "volume" else _shown(m.get("Source") or "", home),
         "destination": m["Destination"], "writable": bool(m["RW"])}
        for m in c["Mounts"]
    ]
    return {
        "project": labels.get("com.docker.compose.project"),
        "service": labels.get("com.docker.compose.service"),
        "image": config["Image"],
        "image_id": c["Image"],
        "revision": labels.get("org.opencontainers.image.revision"),
        "user": user,
        "root": user.partition(":")[0] in ("", "0", "root"),
        "privileged": bool(host["Privileged"]),
        "cap_add": sorted(host.get("CapAdd") or []),
        "cap_drop": sorted(host.get("CapDrop") or []),
        "security_opt": sorted(host.get("SecurityOpt") or []),
        "read_only": bool(host.get("ReadonlyRootfs")),
        "network_mode": host["NetworkMode"],
        "pid_mode": host.get("PidMode") or "",
        "ipc_mode": host.get("IpcMode") or "",
        "devices": sorted(d["PathOnHost"] for d in host.get("Devices") or []),
        "ports": sorted(
            ({"host_ip": b["HostIp"], "host_port": int(b["HostPort"]), "container": port}
             for port, bindings in (c["NetworkSettings"].get("Ports") or {}).items() for b in bindings or []),
            key=lambda p: (p["host_port"], p["host_ip"]),
        ),
        "mounts": sorted(mounts, key=lambda m: m["destination"]),
        "docker_socket": any(Path(m.get("Source") or "").name.startswith("docker.sock")
                             or m["Destination"].endswith("/docker.sock") for m in c["Mounts"]),
        "healthcheck": bool(healthcheck) and healthcheck != ["NONE"],
        "health": (state.get("Health") or {}).get("Status"),
        "restart": (host.get("RestartPolicy") or {}).get("Name") or "no",
    }


def engine(ctx: Context) -> dict[str, Any]:
    server = output(ctx.run, ["docker", "version", "--format", "{{.Server.Version}}"]).strip()
    if not server:
        raise unreadable("docker version")
    return {"version": server, "running": sorted(container_name(c) for c in inspect_running(ctx))}


def containers(ctx: Context) -> Iterable[Item]:
    for c in sorted(inspect_running(ctx), key=container_name):
        yield Item(id="docker.container", subject=container_name(c), status="ok", value=describe(c, ctx.home))


CHECKS: dict[str, Check] = {"docker.engine": engine, "docker.container": containers}
