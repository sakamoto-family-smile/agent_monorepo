"""iPhone から秘密の値を設定ファイルに入れるページを、短い時間だけ開く。

    python3 -m secret_form household
    python3 -m secret_form household --only LINE_CHANNEL_ACCESS_TOKEN
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from pathlib import Path

from .envfile import create_from_example
from .forms import FORMS, REPO_ROOT, select_fields
from .server import FormServer
from .session import FormSession
from .tailnet import HTTPS_PORT, TailnetError, current_node, start_serve

DEFAULT_MINUTES = 15
MAX_MINUTES = 60
POLL_SECONDS = 0.5
# 最後の画面を送り終えるまで待つ
LINGER_SECONDS = 2


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="secret_form", description=__doc__.splitlines()[0])
    p.add_argument("form", choices=sorted(FORMS))
    p.add_argument("--only", action="append", help="この項目だけを出す (繰り返し可)")
    p.add_argument("--minutes", type=int, default=DEFAULT_MINUTES, help=f"開いておく時間 (最大 {MAX_MINUTES})")
    p.add_argument("--root", type=Path, default=REPO_ROOT, help="設定ファイルのあるリポジトリ (worktree から使うとき)")
    args = p.parse_args(argv)
    if not 1 <= args.minutes <= MAX_MINUTES:
        p.error(f"--minutes は 1〜{MAX_MINUTES} です")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    form = FORMS[args.form]
    env_path = args.root / form.env_file
    create_from_example(env_path)
    if not env_path.is_file() or env_path.is_symlink():
        print(f"設定ファイルがありません: {env_path}", file=sys.stderr)
        return 2
    try:
        fields = select_fields(form, args.only)
        node = current_node()
    except (ValueError, TailnetError) as e:
        print(e, file=sys.stderr)
        return 2

    session = FormSession(form, fields, env_path)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    server = FormServer(session, owner=node.owner, ttl_seconds=args.minutes * 60)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = start_serve(server.server_port)
    try:
        print(f"https://{node.host}:{HTTPS_PORT}{server.path}", flush=True)
        while server.seconds_left() and not server.is_done:
            if proxy.poll() is not None:
                print("tailscale serve が止まりました", file=sys.stderr)
                return 1
            time.sleep(POLL_SECONDS)
        if server.is_done:
            time.sleep(LINGER_SECONDS)
    finally:
        proxy.terminate()
        proxy.wait(timeout=10)
        server.shutdown()
    print("入力が終わったので閉じました" if server.is_done else "時間切れで閉じました")
    missing = [name for name, ok in session.filled().items() if not ok]
    print(f"未入力の項目: {', '.join(missing) or 'なし'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
