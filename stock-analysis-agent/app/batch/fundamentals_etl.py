"""決算の数字の取り直し (PROPOSAL-0020 PR3)。毎晩の処理と同じことを、件数の上限を変えて 1 回流す。

段 1 の版 2 の過去の検証のために、まとめてさかのぼるときに使う::

    python -m batch.fundamentals_etl --from 2020-06-01 --index-days 2000 --max-docs 20000 \\
        --tickers-file /data/sample.json

``--tickers-file`` (銘柄の JSON の配列) を省けば、今月のユニバースの銘柄を読む。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date

from agents.screening.fundamentals import run_nightly, sync_fundamentals
from services.database import init_db

logger = logging.getLogger(__name__)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="fundamentals-etl", description="EDINET の決算の数字を読む")
    parser.add_argument("--from", dest="since", type=date.fromisoformat, required=True, help="さかのぼる最初の日")
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="この日の前日から取る (既定は今日)")
    parser.add_argument("--index-days", type=int, default=60, help="1 回に取る書類一覧の日数")
    parser.add_argument("--max-docs", type=int, default=1500, help="1 回に読む書類の数")
    parser.add_argument("--tickers-file", default=None, help="銘柄 (7203.T の形) の JSON の配列")
    return parser.parse_args(argv)


async def main_async(argv: list[str]) -> int:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    await init_db()
    today = args.today or date.today()
    if args.tickers_file:
        with open(args.tickers_file, encoding="utf-8") as f:
            tickers = json.load(f)
        result = await sync_fundamentals(
            tickers, today=today, since=args.since, index_days=args.index_days, max_docs=args.max_docs
        )
    else:
        import config

        config.settings.fundamentals_from = args.since.isoformat()
        config.settings.fundamentals_index_days = args.index_days
        config.settings.fundamentals_max_docs = args.max_docs
        result = await run_nightly(today)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def main() -> int:
    return asyncio.run(main_async(sys.argv[1:]))


if __name__ == "__main__":
    sys.exit(main())
