#!/usr/bin/env python3
"""llm-eval がエージェントの内部 API (`GET /internal/reports`) を読むためのトークンを作る (PROPOSAL-0018)。

同じ乱数を、エージェントの env の INTERNAL_API_TOKEN と llm-eval の env の AGENT_API_TOKEN に書く。
値は画面に出さない。新しく作る env は 600 にする。エージェントと llm-eval は書いたあとで再起動する。
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from issue_key import set_env_value


def write(path: Path, name: str, value: str) -> None:
    created = not path.exists()
    set_env_value(path, name, value)
    if created:
        os.chmod(path, 0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-env-file", type=Path, required=True)
    parser.add_argument("--eval-env-file", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.agent_env_file.exists():
        print(f"{args.agent_env_file} がありません", file=sys.stderr)
        return 1
    token = secrets.token_urlsafe(32)
    write(args.agent_env_file, "INTERNAL_API_TOKEN", token)
    write(args.eval_env_file, "AGENT_API_TOKEN", token)
    print(f"{args.agent_env_file} の INTERNAL_API_TOKEN と {args.eval_env_file} の AGENT_API_TOKEN に書き込みました")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
