"""段 2 (PROPOSAL-0020 PR4) を 1 回流す。定期処理と同じことを、件数の上限を変えて試すときに使う::

    python -m batch.screen_stage2 --max 25 --controls 5

直近の段 1 の回から段 2 の回をまだ作っていなければ、軽い LLM で点数を付けて保存する。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date

from agents.screening.llm_screen import run_stage2
from services.database import init_db


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="screen-stage2", description="段 2 の軽い LLM の点数付けを 1 回流す")
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="この日を今日とみなす")
    parser.add_argument("--max", type=int, default=None, help="1 回に頼む件数の上限 (SCREEN_STAGE2_MAX)")
    parser.add_argument("--controls", type=int, default=None, help="対照の数 (SCREEN_STAGE2_CONTROLS)")
    return parser.parse_args(argv)


async def main_async(argv: list[str]) -> int:
    import config

    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.max is not None:
        config.settings.screen_stage2_max = args.max
    if args.controls is not None:
        config.settings.screen_stage2_controls = args.controls
    await init_db()
    print(json.dumps(await run_stage2(args.today), ensure_ascii=False))
    return 0


def main() -> int:
    return asyncio.run(main_async(sys.argv[1:]))


if __name__ == "__main__":
    sys.exit(main())
