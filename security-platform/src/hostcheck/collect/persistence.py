"""常駐するものと、管理者の権限。前回から増えていないかを detection が比べる。

ログイン項目の一覧 (``sfltool dumpbtm``) は管理者の許可を求めて止まるので使わない。
ログイン項目から起動した常駐プログラムは、読み込み済みのジョブとして ``persistence.loaded_jobs`` に出る。
"""
from __future__ import annotations

import hashlib
import plistlib
import re
from pathlib import Path
from typing import Any

from ..command import Unknown, output, unreadable
from . import Check, Context

SYSTEM_LAUNCH_DIRS = ("/Library/LaunchAgents", "/Library/LaunchDaemons")
SUDOERS = Path("/etc/sudoers")
SUDOERS_DIR = Path("/etc/sudoers.d")
# アプリのジョブは application.<bundle id>.<番号>.<番号> で、番号は起動のたびに変わる
_APP_JOB = re.compile(r"^application\.(.+?)(?:\.\d+)+$")


def _launch_file(path: Path, home: Path) -> dict[str, Any]:
    shown = f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)
    try:
        body = path.read_bytes()
    except OSError:
        return {"path": shown, "sha256": None, "label": None, "program": None}
    label = program = None
    try:
        data = plistlib.loads(body)
    except Exception:  # 壊れた plist でも、ファイルがあることは残す
        data = None
    if isinstance(data, dict):
        args = data.get("ProgramArguments")
        label = data.get("Label")
        # 残りの引数や環境変数には認証情報が入りうるので残さない。変化は sha256 で分かる
        program = data.get("Program") or (args[0] if isinstance(args, list) and args else None)
    return {
        "path": shown, "sha256": hashlib.sha256(body).hexdigest(),
        "label": label if isinstance(label, str) else None,
        "program": program if isinstance(program, str) else None,
    }


def launch_files(ctx: Context) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    for directory in (*map(Path, SYSTEM_LAUNCH_DIRS), ctx.home / "Library/LaunchAgents"):
        try:
            entries = sorted(directory.iterdir())
        except FileNotFoundError:
            continue
        except OSError as e:
            raise Unknown(f"{directory.name} の一覧を読めません ({type(e).__name__})") from e
        files += [_launch_file(p, ctx.home) for p in entries if p.suffix == ".plist"]
    return {"files": files}


def _third_party(labels: list[str]) -> list[str]:
    return sorted({n for n in labels if not n.startswith(("com.apple.", "application."))})


def _apps(labels: list[str]) -> list[str]:
    names = {m.group(1) for label in labels if (m := _APP_JOB.match(label))}
    return sorted(n for n in names if not n.startswith("com.apple."))


def loaded_jobs(ctx: Context) -> dict[str, Any]:
    """読み込み済みのジョブのうち Apple 以外のもの。``apps`` は画面を持つアプリで、開いているあいだだけ出る。"""
    user = output(ctx.run, ["/bin/launchctl", "list"]).splitlines()
    if not user or user[0].split() != ["PID", "Status", "Label"]:
        raise unreadable("launchctl list")
    system = re.search(
        r"^\tservices = \{\n(.*?)^\t\}", output(ctx.run, ["/bin/launchctl", "print", "system"]),
        re.MULTILINE | re.DOTALL,
    )
    if system is None:
        raise unreadable("launchctl print system")
    labels = [line.split("\t")[-1] for line in user[1:] if line.strip()]
    return {
        "user": _third_party(labels),
        "apps": _apps(labels),
        "system": _third_party([line.split()[-1] for line in system.group(1).splitlines() if line.strip()]),
    }


def cron(ctx: Context) -> dict[str, Any]:
    done = ctx.run(["/usr/bin/crontab", "-l"])
    if done.code == 0:
        return {"sha256": hashlib.sha256(done.out.encode()).hexdigest()}
    if "no crontab for" in done.err:
        return {"sha256": None}
    raise Unknown(f"crontab -l が失敗しました (終了コード {done.code})")


def profiles(ctx: Context) -> dict[str, Any]:
    enrollment = output(ctx.run, ["/usr/bin/profiles", "status", "-type", "enrollment"])
    mdm = re.search(r"^MDM enrollment: (Yes|No)", enrollment, re.MULTILINE)
    if mdm is None:
        raise unreadable("profiles status")
    listed = output(ctx.run, ["/usr/bin/profiles", "list"])
    found = sorted(set(re.findall(r"profileIdentifier: (\S+)", listed)))
    if not found and "no configuration profiles installed" not in listed:
        raise unreadable("profiles list")
    return {"mdm": mdm.group(1) == "Yes", "user_profiles": found}


def admins(ctx: Context) -> dict[str, Any]:
    text = output(ctx.run, ["/usr/bin/dscl", ".", "-read", "/Groups/admin", "GroupMembership"])
    head, _, names = text.partition(":")
    if head.strip() != "GroupMembership" or not names.split():
        raise unreadable("dscl")
    return {"users": sorted(names.split())}


def sudoers(ctx: Context) -> dict[str, Any]:
    """中身は管理者しか読めないので、ファイルの一覧と更新日時の変化を見る。"""
    try:
        paths = [SUDOERS, *sorted(SUDOERS_DIR.iterdir())]
        files = [{"path": str(p), "size": s.st_size, "mtime": int(s.st_mtime)} for p in paths for s in (p.stat(),)]
    except OSError as e:
        raise Unknown(f"sudoers の一覧を読めません ({type(e).__name__})") from e
    return {"files": files}


CHECKS: dict[str, Check] = {
    "persistence.launch_files": launch_files,
    "persistence.loaded_jobs": loaded_jobs,
    "persistence.cron": cron,
    "persistence.profiles": profiles,
    "persistence.admins": admins,
    "persistence.sudoers": sudoers,
}
