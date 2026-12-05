"""段 3 (PROPOSAL-0020 PR5) を 1 回流す。定期処理と同じことを、件数の上限を変えて試すときに使う::

    python -m batch.screen_stage3 --max 2 --controls 1 --top 1

直近の段 2 の回から段 3 の回をまだ作っていなければ、詳細レポートで分析し、順位を付けて保存する。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date

from agents.screening.stage3 import run_stage3
from instrumentation import setup_observability, shutdown_observability
from services.database import init_db


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="screen-stage3", description="段 3 の詳細レポートを 1 回流す")
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="この日を今日とみなす")
    parser.add_argument("--max", type=int, default=None, help="1 回に頼む件数の上限 (SCREEN_STAGE3_MAX)")
    parser.add_argument("--controls", type=int, default=None, help="対照の数 (SCREEN_STAGE3_CONTROLS)")
    parser.add_argument("--top", type=int, default=None, help="上位の数 (SCREEN_STAGE3_TOP)")
    return parser.parse_args(argv)


async def main_async(argv: list[str]) -> int:
    import config

    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.max is not None:
        config.settings.screen_stage3_max = args.max
    if args.controls is not None:
        config.settings.screen_stage3_controls = args.controls
    if args.top is not None:
        config.settings.screen_stage3_top = args.top
    await init_db()
    # 詳細レポートの分析は利用ログ (analytics) を書くので、サーバーの起動時と同じく用意する
    setup_observability()
    try:
        print(json.dumps(await run_stage3(args.today), ensure_ascii=False))
    finally:
        await shutdown_observability()
    return 0


def main() -> int:
    return asyncio.run(main_async(sys.argv[1:]))


if __name__ == "__main__":
    sys.exit(main())
