"""Mac とコンテナの状態の収集。コマンドの出力は macOS 27.3 / Docker 29 の実物の形。"""
from __future__ import annotations

import copy
import json
import plistlib
from pathlib import Path
from typing import Any

import pytest

from src.hostcheck import command
from src.hostcheck.collect import (
    Context,
    collect,
    docker,
    macos,
    network,
    persistence,
    run_check,
    tailscale,
)
from src.hostcheck.command import Output, Unknown

SECRET = "s3cr3t-value"


class FakeRunner:
    """argv の前方一致で出力を返す。登録の無いコマンドは起動できないものとして扱う。"""

    def __init__(self, outputs: dict[str, str | Output]) -> None:
        self.outputs = outputs

    def __call__(self, argv: list[str]) -> Output:
        line = " ".join(argv)
        for prefix, result in self.outputs.items():
            if line.startswith(prefix):
                return result if isinstance(result, Output) else Output(0, result)
        raise Unknown(f"{argv[0]} を起動できません (FileNotFoundError)")


@pytest.fixture
def make_ctx(tmp_path):
    def make(outputs: dict[str, str | Output] | None = None, netstat: str | None = None) -> Context:
        return Context(tmp_path / "home", tmp_path / "main", netstat, FakeRunner(outputs or {}))

    return make


def unknown_reason(check, ctx: Context) -> str:
    [item] = run_check("x", check, ctx)
    assert item.status == "unknown", item
    return item.reason


# ── macOS ───────────────────────────────────────────────────────────────────
def test_macos_version(make_ctx):
    ctx = make_ctx({"/usr/bin/sw_vers": "ProductName:\t\tmacOS\nProductVersion:\t\t27.3.1\nBuildVersion:\t\t26C91\n"})
    assert macos.version(ctx) == {"version": "27.3.1", "build": "26C91"}


@pytest.mark.parametrize(("check", "argv", "on", "off", "odd"), [
    (macos.filevault, "/usr/bin/fdesetup", "FileVault is On.\n", "FileVault is Off.\n", "FileVault is Busy.\n"),
    (macos.sip, "/usr/bin/csrutil", "System Integrity Protection status: enabled.\n",
     "System Integrity Protection status: disabled.\n",
     "System Integrity Protection status: unknown (Custom Configuration).\n"),
    (macos.gatekeeper, "/usr/sbin/spctl", "assessments enabled\n", Output(1, "assessments disabled\n"), ""),
])
def test_on_off_settings(make_ctx, check, argv, on, off, odd):
    assert check(make_ctx({argv: on})) == {"enabled": True}
    assert check(make_ctx({argv: off})) == {"enabled": False}
    assert "解釈できません" in unknown_reason(check, make_ctx({argv: odd}))


@pytest.mark.parametrize(("state", "enabled"), [(0, False), (1, True), (2, True)])
def test_firewall(make_ctx, state, enabled):
    ctx = make_ctx({
        f"{macos.FIREWALL} --getglobalstate": f"Firewall is whatever. (State = {state})\n",
        f"{macos.FIREWALL} --getblockall": "Firewall has block all state set to disabled.\n",
        f"{macos.FIREWALL} --getstealthmode": "Firewall stealth mode is off\n",
    })
    assert macos.firewall(ctx) == {"enabled": enabled, "block_all": False, "stealth": False}


def test_auto_update_keeps_unset_keys_as_null(make_ctx):
    prefs = plistlib.dumps({"AutomaticDownload": True, "CriticalUpdateInstall": False}).decode()
    ctx = make_ctx({"/usr/bin/defaults export": prefs,
                    "/usr/sbin/softwareupdate": "Automatic checking for updates is turned on\n"})
    assert macos.auto_update(ctx) == {
        "check": True, "download": True, "install_macos": None,
        "install_security_data": None, "install_security_response": False,
    }


def test_unreadable_preferences_are_unknown(make_ctx):
    empty = plistlib.dumps({}).decode()
    assert "読めません" in unknown_reason(macos.login, make_ctx({"/usr/bin/defaults export": empty}))
    assert "解釈できません" in unknown_reason(macos.login, make_ctx({"/usr/bin/defaults export": "oops"}))


def test_login_does_not_keep_user_names(make_ctx):
    prefs = plistlib.dumps({"autoLoginUser": "alice", "GuestEnabled": False}).decode()
    assert macos.login(make_ctx({"/usr/bin/defaults export": prefs})) == {"auto_login": True, "guest": False}


@pytest.mark.parametrize(("text", "value"), [
    ("screenLock delay is 300 seconds", {"enabled": True, "delay_seconds": 300}),
    ("screenLock delay is immediate", {"enabled": True, "delay_seconds": 0}),
    ("screenLock is off", {"enabled": False, "delay_seconds": None}),
])
def test_screen_lock_reads_stderr(make_ctx, text, value):
    ctx = make_ctx({"/usr/sbin/sysadminctl": Output(0, "", f"2026-12-29 12:13:29 sysadminctl[1:2] {text}\n")})
    assert macos.screen_lock(ctx) == value


def test_sharing(make_ctx):
    outputs: dict[str, str | Output] = {
        "/bin/launchctl print system/com.apple.screensharing": "system/com.apple.screensharing = {\n",
        "/bin/launchctl print system/": Output(113, "", "Could not find service"),
        "/usr/sbin/sharing": "\t\tList of Share Points\nname:\t\tPublic\n\tsmb:\t{\n    \t\tguest access:\t1\n\t}\n",
    }
    assert macos.sharing(make_ctx(outputs)) == {
        "screen_sharing": True, "remote_login": False, "file_sharing": False, "guest_share_points": 1}
    outputs["/bin/launchctl print system/"] = Output(1, "", "boom")
    assert "終了コード 1" in unknown_reason(macos.sharing, make_ctx(outputs))


def test_xprotect_and_power(make_ctx):
    ctx = make_ctx({
        "/usr/bin/xprotect version": "Version: 5380 Installed: 2026-12-19 00:03:47 +0000\n",
        "/usr/bin/xprotect status": "XProtect launch scans: enabled\nXProtect background scans: disabled\n",
        "/usr/bin/pmset": "AC Power:\n displaysleep         10\n sleep                0\n autorestart          0\n disksleep   10\n",
    })
    assert macos.xprotect(ctx) == {"version": "5380", "installed_at": "2026-12-19T00:03:47Z",
                                   "launch_scans": True, "background_scans": False}
    assert macos.power(ctx) == {"sleep_minutes": 0, "display_sleep_minutes": 10, "restart_after_power_failure": False}


# ── 常駐するもの ────────────────────────────────────────────────────────────
def test_launch_files_hide_arguments(make_ctx, monkeypatch, tmp_path):
    system = tmp_path / "LaunchDaemons"
    system.mkdir()
    monkeypatch.setattr(persistence, "SYSTEM_LAUNCH_DIRS", (str(system), str(tmp_path / "missing")))
    ctx = make_ctx()
    user = ctx.home / "Library/LaunchAgents"
    user.mkdir(parents=True)
    (user / "a.plist").write_bytes(plistlib.dumps({
        "Label": "a", "ProgramArguments": ["/bin/tool", f"--token={SECRET}"], "EnvironmentVariables": {"K": SECRET}}))
    (system / "broken.plist").write_text("not a plist")
    (system / "note.txt").write_text("skip")
    files = persistence.launch_files(ctx)["files"]
    assert [(f["path"], f["label"], f["program"]) for f in files] == [
        (str(system / "broken.plist"), None, None), ("~/Library/LaunchAgents/a.plist", "a", "/bin/tool")]
    assert all(len(f["sha256"]) == 64 for f in files)
    assert SECRET not in json.dumps(files)


def test_loaded_jobs(make_ctx):
    ctx = make_ctx({
        "/bin/launchctl list": "PID\tStatus\tLabel\n1\t0\tcom.apple.x\n-\t0\tlocal.job\n"
                               "2\t0\tapplication.com.docker.docker.604951.605049\n"
                               "3\t0\tapplication.com.apple.Safari.1.2\n",
        "/bin/launchctl print system":
            "com.apple.xpc.launchd.domain.system = {\n\ttype = system\n\tservices = {\n"
            "\t\t       0      - \tcom.apple.lskdd\n\t\t      12      - \tcom.evil.daemon\n\t}\n\n"
            "\tunmanaged processes = {\n\t\tnot.a.service\n\t}\n}\n",
    })
    assert persistence.loaded_jobs(ctx) == {
        "user": ["local.job"], "apps": ["com.docker.docker"], "system": ["com.evil.daemon"]}


def test_cron(make_ctx):
    assert persistence.cron(make_ctx({"/usr/bin/crontab": Output(1, "", "crontab: no crontab for a\n")})) == {
        "sha256": None}
    assert persistence.cron(make_ctx({"/usr/bin/crontab": f"* * * * * x {SECRET}\n"}))["sha256"]
    assert "終了コード 2" in unknown_reason(persistence.cron, make_ctx({"/usr/bin/crontab": Output(2, "")}))


def test_profiles(make_ctx):
    enrollment = "Enrolled via DEP: No\nMDM enrollment: No\n"
    none = make_ctx({"/usr/bin/profiles status": enrollment,
                     "/usr/bin/profiles list": "There are no configuration profiles installed for user 'a'\n"})
    assert persistence.profiles(none) == {"mdm": False, "user_profiles": []}
    some = make_ctx({"/usr/bin/profiles status": enrollment,
                     "/usr/bin/profiles list": "a[1] attribute: profileIdentifier: com.example.vpn\n"})
    assert persistence.profiles(some)["user_profiles"] == ["com.example.vpn"]
    odd = make_ctx({"/usr/bin/profiles status": enrollment, "/usr/bin/profiles list": "???\n"})
    assert "解釈できません" in unknown_reason(persistence.profiles, odd)


def test_admins(make_ctx):
    assert persistence.admins(make_ctx({"/usr/bin/dscl": "GroupMembership: root alice\n"})) == {
        "users": ["alice", "root"]}


# ── ネットワーク ────────────────────────────────────────────────────────────
HEADER = "Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)          process:pid\n"


def _line(local: str, process: str, state: str = "LISTEN") -> str:
    return (f"tcp4       0      0  {local}         *.*                    {state}                 0            0"
            f"  131072  131072 {process}   00100 00000006 0000000000006d73 00000000 00000800      1      0 000000\n")


def test_listening_ports(make_ctx):
    text = HEADER + "".join([
        _line("127.0.0.1.8002", "com.docker.backe:2942"), _line("*.5000", "AirPlay Receiver:1498"),
        _line("*.5000", "AirPlay Receiver:1498"), _line("::1.631", "cupsd:9"), _line("192.168.1.9.22", "sshd:1"),
        _line("2400:4051:5502:5.80", "web:3"), _line("192.168.1.9.4", "curl:5", "ESTABLISHED"),
    ])
    assert [(p["port"], p["scope"], p["process"]) for p in network.listening(make_ctx(netstat=text))["tcp"]] == [
        (22, "interface", "sshd"), (80, "interface", "web"), (631, "loopback", "cupsd"),
        (5000, "all", "AirPlay Receiver"), (8002, "loopback", "com.docker.backe")]


@pytest.mark.parametrize("text", [None, "", HEADER + "tcp4 0 0 *.22 *.* LISTEN new-format\n"])
def test_hidden_or_odd_netstat_is_unknown(make_ctx, text):
    """署名の無い親から起動した netstat は、空の結果を成功として返す。「待ち受けなし」と取り違えない。"""
    assert unknown_reason(network.listening, make_ctx(netstat=text))


# ── Docker ──────────────────────────────────────────────────────────────────
def container(name: str = "app-1", **changes: Any) -> dict[str, Any]:
    c: dict[str, Any] = {
        "Id": f"id-{name}", "Name": f"/{name}", "Image": "sha256:aa", "Path": "run", "Args": [f"--key={SECRET}"],
        "State": {"Health": {"Status": "healthy", "Log": [{"Output": SECRET}]}},
        "Config": {"Image": "app:local", "User": "501:20", "Env": [f"TOKEN={SECRET}"], "Cmd": [SECRET],
                   "Healthcheck": {"Test": ["CMD", "curl", SECRET]},
                   "Labels": {"com.docker.compose.project": "app", "com.docker.compose.service": "web",
                              "private": SECRET}},
        "HostConfig": {"Privileged": False, "CapAdd": None, "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                       "ReadonlyRootfs": True, "NetworkMode": "app_default", "PidMode": "", "IpcMode": "private",
                       "Devices": None, "RestartPolicy": {"Name": "unless-stopped"}},
        "Mounts": [{"Type": "volume", "Name": "app_data", "Source": "/var/lib/docker/x", "Destination": "/data", "RW": True}],
        "NetworkSettings": {"Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8004"}], "9000/tcp": None}},
    }
    c = copy.deepcopy(c)
    for key, value in changes.items():
        c[key] = {**c[key], **value} if isinstance(value, dict) else value
    return c


def docker_outputs(*containers: dict[str, Any]) -> dict[str, str | Output]:
    return {"docker ps": "\n".join(c["Id"] for c in containers), "docker inspect": json.dumps(containers),
            "docker version": "29.8.2\n"}


def test_containers_keep_only_chosen_fields(make_ctx):
    ctx = make_ctx(docker_outputs(container()))
    [item] = run_check("docker.container", docker.containers, ctx)
    assert item.subject == "app-1" and item.status == "ok"
    v = item.value
    assert (v["project"], v["service"], v["root"], v["cap_drop"], v["healthcheck"]) == (
        "app", "web", False, ["ALL"], True)
    assert v["ports"] == [{"host_ip": "127.0.0.1", "host_port": 8004, "container": "8080/tcp"}]
    assert v["mounts"] == [{"type": "volume", "source": "app_data", "destination": "/data", "writable": True}]
    assert SECRET not in item.model_dump_json()
    assert docker.engine(ctx) == {"version": "29.8.2", "running": ["app-1"]}


@pytest.mark.parametrize(("user", "root"), [("", True), ("0:0", True), ("root", True), ("runner", False), ("1000", False)])
def test_root_user(make_ctx, user, root):
    assert docker.describe(container(Config={"User": user}), Path("/h"))["root"] is root


def test_dangerous_container_is_visible(make_ctx):
    ctx = make_ctx()
    c = container(HostConfig={"Privileged": True, "PidMode": "host"}, Config={"Healthcheck": None}, State={"Health": None},
                  Mounts=[{"Type": "bind", "Source": "/host_mnt/var/run/docker.sock.raw",
                           "Destination": "/var/run/docker.sock", "RW": True},
                          {"Type": "bind", "Source": f"/host_mnt{ctx.home}/x", "Destination": "/x", "RW": False}],
                  NetworkSettings={"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "80"}]}})
    v = docker.describe(c, ctx.home)
    assert v["privileged"] and v["docker_socket"] and v["pid_mode"] == "host" and not v["healthcheck"]
    assert v["ports"][0]["host_ip"] == "0.0.0.0"
    assert [m["source"] for m in v["mounts"]] == ["/var/run/docker.sock.raw", "~/x"]


def test_docker_stopped_is_unknown_not_empty(make_ctx):
    ctx = make_ctx({"docker": Output(1, "", "failed to connect to the docker API\n")})
    for check in (docker.engine, docker.containers, tailscale.sidecars, tailscale.sidecar_drift):
        assert "docker API" in unknown_reason(check, ctx)


def test_inspect_retries_when_a_container_ends(make_ctx):
    calls: list[str] = []
    good = docker_outputs(container())

    def run(argv: list[str]) -> Output:
        calls.append(argv[1])
        if argv[1] == "inspect" and calls.count("inspect") == 1:
            return Output(1, "[]", "No such container")
        return FakeRunner(good)(argv)

    ctx = make_ctx()
    assert len(docker.inspect_running(Context(ctx.home, ctx.main_mirror, None, run))) == 1


# ── Tailscale ───────────────────────────────────────────────────────────────
def serve(host: str, path: str = "/api/line/", **extra: Any) -> dict[str, Any]:
    return {"TCP": {"443": {"HTTPS": True}},
            "Web": {f"{host}:443": {"Handlers": {path: {"Proxy": f"http://backend:8080{path}"}}}},
            "AllowFunnel": {f"{host}:443": True}, **extra}


ACTUAL = serve("stock.example.ts.net")


@pytest.fixture
def sidecar_env(make_ctx):
    def make(actual: dict[str, Any]) -> Context:
        ctx = make_ctx()
        repo = ctx.home / "repo"
        (repo / ".git").mkdir(parents=True)
        declared = ctx.main_mirror / "svc/config/serve.json"
        declared.parent.mkdir(parents=True)
        declared.write_text(json.dumps(serve("${TS_CERT_DOMAIN}")))
        c = container("ts-1", Config={"Image": "tailscale/tailscale:v1.90.6"}, Mounts=[
            {"Type": "bind", "Source": f"/host_mnt{repo}/svc/config/serve.json", "Destination": "/config/serve.json", "RW": False}])
        outputs = {"docker exec id-ts-1 tailscale version": "1.90.6\n  tailscale commit: x\n",
                   "docker exec id-ts-1 tailscale serve": json.dumps(actual), **docker_outputs(c, container())}
        return make_ctx(outputs)

    return make


def test_sidecar_matches_main(sidecar_env):
    ctx = sidecar_env(ACTUAL)
    [item] = run_check("s", tailscale.sidecars, ctx)
    assert item.value == {"version": "1.90.6", "published": [
        {"port": 443, "path": "/api/line/", "target": "http://backend:8080/api/line/", "funnel": True, "service": None}]}
    [drift] = run_check("d", tailscale.sidecar_drift, ctx)
    assert drift.value == {"file": "svc/config/serve.json", "matches": True, "extra": [], "missing": []}


@pytest.mark.parametrize("actual", [
    serve("stock.example.ts.net", "/"),
    {**ACTUAL, "Foreground": {"session": serve("stock.example.ts.net", "/debug")}},
    {**ACTUAL, "Services": {"svc:x": serve("x.example.ts.net")}},
    {**ACTUAL, "TCP": {**ACTUAL["TCP"], "22": {"TCPForward": "localhost:22"}}},
])
def test_unexpected_publication_is_drift(sidecar_env, actual):
    [drift] = run_check("d", tailscale.sidecar_drift, sidecar_env(actual))
    assert drift.value["matches"] is False and drift.value["extra"]


def test_unknown_serve_format_and_missing_mirror(sidecar_env):
    ctx = sidecar_env({**ACTUAL, "NewKind": {}})
    [item] = run_check("s", tailscale.sidecars, ctx)
    assert item.status == "unknown" and item.subject == "ts-1"
    (ctx.main_mirror / "svc/config/serve.json").unlink()
    [drift] = run_check("d", tailscale.sidecar_drift, ctx)
    assert drift.status == "unknown" and "main の写し" in drift.reason


def test_host_without_tailscale(make_ctx, monkeypatch, tmp_path):
    monkeypatch.setattr(tailscale, "APP", tmp_path / "none")
    assert tailscale.host(make_ctx()) == {"installed": False, "published": []}


# ── 全体 ────────────────────────────────────────────────────────────────────
def test_every_check_reports_something_when_nothing_works(make_ctx, monkeypatch, tmp_path):
    monkeypatch.setattr(tailscale, "APP", tmp_path)  # 入っているが動かない
    snapshot = collect("mac-1", make_ctx())
    ids = {i.id for i in snapshot.items}
    assert {"macos.firewall", "network.listening", "docker.engine", "docker.container", "tailscale.host"} <= ids
    commands = [i for i in snapshot.items if i.id not in ("persistence.launch_files", "persistence.sudoers")]
    assert all(i.status == "unknown" and i.reason for i in commands)


def test_exception_text_is_not_kept(make_ctx):
    def broken(ctx: Context) -> dict[str, Any]:
        raise KeyError(SECRET)

    reason = unknown_reason(broken, make_ctx())
    assert "KeyError" in reason and SECRET not in reason


def test_run_command_reports_timeout_and_missing_command(monkeypatch):
    monkeypatch.setattr(command, "COMMAND_TIMEOUT", 0.1)
    with pytest.raises(Unknown, match="終わりませんでした"):
        command.run_command(["sleep", "5"])
    with pytest.raises(Unknown, match="起動できません"):
        command.run_command(["/no/such/command"])
