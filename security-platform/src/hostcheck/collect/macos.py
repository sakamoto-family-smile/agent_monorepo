"""macOS の版と設定 (管理者権限なしで読めるものだけ)。"""
from __future__ import annotations

import plistlib
import re
from typing import Any

from ..command import Output, Unknown, output, unreadable
from . import Check, Context

FIREWALL = "/usr/libexec/ApplicationFirewall/socketfilterfw"
LAUNCHCTL_NOT_FOUND = 113
# 「共有」の項目 → それを受け持つ launchd のサービス (読み込まれていれば有効)
SHARING_SERVICES = {
    "screen_sharing": "com.apple.screensharing",
    "remote_login": "com.openssh.sshd",
    "file_sharing": "com.apple.smbd",
}
UPDATE_KEYS = {
    "download": "AutomaticDownload",
    "install_macos": "AutomaticallyInstallMacOSUpdates",
    "install_security_data": "ConfigDataInstall",
    "install_security_response": "CriticalUpdateInstall",
}


def _search(pattern: str, text: str, what: str) -> re.Match[str]:
    found = re.search(pattern, text, re.MULTILINE)
    if found is None:
        raise unreadable(what)
    return found


def _on_off(text: str, on: str, off: str, what: str) -> bool:
    if re.search(on, text, re.MULTILINE):
        return True
    if re.search(off, text, re.MULTILINE):
        return False
    raise unreadable(what)


def _preferences(ctx: Context, domain: str) -> dict[str, Any]:
    text = output(ctx.run, ["/usr/bin/defaults", "export", domain, "-"])
    try:
        data = plistlib.loads(text.encode())
    except (plistlib.InvalidFileException, ValueError, SyntaxError) as e:
        raise unreadable(f"{domain} の設定") from e
    # 読めない・存在しないドメインは空の辞書が返る。既定値のままと区別できないので unknown にする
    if not isinstance(data, dict) or not data:
        raise Unknown(f"{domain} の設定を読めません")
    return data


def version(ctx: Context) -> dict[str, Any]:
    text = output(ctx.run, ["/usr/bin/sw_vers"])
    return {
        "version": _search(r"^ProductVersion:\s*(\d[\d.]*)", text, "sw_vers").group(1),
        "build": _search(r"^BuildVersion:\s*(\w+)", text, "sw_vers").group(1),
    }


def filevault(ctx: Context) -> dict[str, Any]:
    text = output(ctx.run, ["/usr/bin/fdesetup", "status"])
    return {"enabled": _on_off(text, r"^FileVault is On\.", r"^FileVault is Off\.", "fdesetup")}


def sip(ctx: Context) -> dict[str, Any]:
    text = output(ctx.run, ["/usr/bin/csrutil", "status"])
    return {"enabled": _on_off(text, r"status: enabled\.?$", r"status: disabled\.?$", "csrutil")}


def gatekeeper(ctx: Context) -> dict[str, Any]:
    done: Output = ctx.run(["/usr/sbin/spctl", "--status"])  # 無効のときは終了コードが 0 でないことがある
    return {"enabled": _on_off(done.out + done.err, r"^assessments enabled", r"^assessments disabled", "spctl")}


def firewall(ctx: Context) -> dict[str, Any]:
    state = output(ctx.run, [FIREWALL, "--getglobalstate"])
    block_all = output(ctx.run, [FIREWALL, "--getblockall"])
    stealth = output(ctx.run, [FIREWALL, "--getstealthmode"])
    return {
        "enabled": int(_search(r"\(State = (\d)\)", state, "ファイアウォール").group(1)) > 0,
        "block_all": _on_off(block_all, r"enabled", r"disabled", "ファイアウォール (すべてブロック)"),
        "stealth": _on_off(stealth, r"\bon\b", r"\boff\b", "ファイアウォール (ステルス)"),
    }


def auto_update(ctx: Context) -> dict[str, Any]:
    prefs = _preferences(ctx, "/Library/Preferences/com.apple.SoftwareUpdate")
    schedule = output(ctx.run, ["/usr/sbin/softwareupdate", "--schedule"])
    return {
        "check": _on_off(schedule, r"turned on", r"turned off", "softwareupdate"),
        # 一度も変えていない設定はキーが無い (null = macOS の既定のまま)
        **{name: bool(prefs[key]) if key in prefs else None for name, key in UPDATE_KEYS.items()},
    }


def screen_lock(ctx: Context) -> dict[str, Any]:
    done = ctx.run(["/usr/sbin/sysadminctl", "-screenLock", "status"])  # 結果は標準エラーに出る
    text = done.out + done.err
    if re.search(r"screenLock is off", text):
        return {"enabled": False, "delay_seconds": None}
    if re.search(r"screenLock delay is immediate", text):
        return {"enabled": True, "delay_seconds": 0}
    return {"enabled": True,
            "delay_seconds": int(_search(r"screenLock delay is (\d+) seconds", text, "sysadminctl").group(1))}


def login(ctx: Context) -> dict[str, Any]:
    prefs = _preferences(ctx, "/Library/Preferences/com.apple.loginwindow")
    return {"auto_login": "autoLoginUser" in prefs, "guest": bool(prefs.get("GuestEnabled", False))}


def sharing(ctx: Context) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for name, service in SHARING_SERVICES.items():
        done = ctx.run(["/bin/launchctl", "print", f"system/{service}"])
        if done.code not in (0, LAUNCHCTL_NOT_FOUND):
            raise Unknown(f"launchctl print が失敗しました (終了コード {done.code})")
        value[name] = done.code == 0
    points = output(ctx.run, ["/usr/sbin/sharing", "-l"])
    if "List of Share Points" not in points:
        raise unreadable("sharing")
    # ファイル共有がオフでも、オンにした瞬間にゲストへ開くフォルダの数
    value["guest_share_points"] = len(re.findall(r"^\s*guest access:\s*1\s*$", points, re.MULTILINE))
    return value


def xprotect(ctx: Context) -> dict[str, Any]:
    text = output(ctx.run, ["/usr/bin/xprotect", "version"])
    found = _search(r"Version: (\d+) Installed: (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) \+0000", text, "xprotect")
    status = output(ctx.run, ["/usr/bin/xprotect", "status"])
    return {
        "version": found.group(1), "installed_at": f"{found.group(2)}T{found.group(3)}Z",
        "launch_scans": _on_off(status, r"launch scans: enabled", r"launch scans: disabled", "xprotect status"),
        "background_scans": _on_off(
            status, r"background scans: enabled", r"background scans: disabled", "xprotect status"),
    }


def power(ctx: Context) -> dict[str, Any]:
    """スリープすると監視も止まるので調べる。"""
    text = output(ctx.run, ["/usr/bin/pmset", "-g", "custom"])
    ac = text.partition("AC Power:")[2]
    return {
        "sleep_minutes": int(_search(r"^\s*sleep\s+(\d+)", ac, "pmset").group(1)),
        "display_sleep_minutes": int(_search(r"^\s*displaysleep\s+(\d+)", ac, "pmset").group(1)),
        "restart_after_power_failure": _search(r"^\s*autorestart\s+(\d)", ac, "pmset").group(1) == "1",
    }


CHECKS: dict[str, Check] = {
    "macos.version": version,
    "macos.filevault": filevault,
    "macos.sip": sip,
    "macos.gatekeeper": gatekeeper,
    "macos.firewall": firewall,
    "macos.auto_update": auto_update,
    "macos.screen_lock": screen_lock,
    "macos.login": login,
    "macos.sharing": sharing,
    "macos.xprotect": xprotect,
    "macos.power": power,
}
