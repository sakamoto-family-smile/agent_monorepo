"""固定のコマンドを引数リストで呼ぶ (シェルは使わない)。"""
from __future__ import annotations

import os
import subprocess  # nosec B404  固定のコマンドを引数リストで呼ぶだけ (シェルは使わない)
from collections.abc import Callable
from dataclasses import dataclass

COMMAND_TIMEOUT = 30
REASON_MAX = 200


class Unknown(Exception):
    """調べられなかった。メッセージはそのまま利用者に見せる理由になる。"""


@dataclass(frozen=True)
class Output:
    code: int
    out: str
    err: str = ""


# (argv) → 結果。コマンドを起動できなければ Unknown を投げる。テストでは差し替える
Runner = Callable[[list[str]], Output]


def run_command(argv: list[str]) -> Output:
    name = os.path.basename(argv[0])
    try:
        done = subprocess.run(  # nosec B603  argv は固定のコマンド
            argv, env={**os.environ, "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=COMMAND_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise Unknown(f"{name} が {COMMAND_TIMEOUT} 秒で終わりませんでした") from e
    except OSError as e:
        raise Unknown(f"{name} を起動できません ({type(e).__name__})") from e
    return Output(done.returncode, done.stdout, done.stderr)


def output(run: Runner, argv: list[str]) -> str:
    """成功したときの標準出力。失敗は Unknown にする (標準出力は理由に含めない)。"""
    done = run(argv)
    if done.code != 0:
        detail = " ".join(done.err.split())[:REASON_MAX]
        raise Unknown(f"{' '.join([os.path.basename(argv[0]), *argv[1:2]])} が失敗しました (終了コード {done.code}) {detail}".rstrip())
    return done.out


def unreadable(what: str) -> Unknown:
    return Unknown(f"{what} の出力を解釈できません")
